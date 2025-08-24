# app.py

# DEPLOYMENT FIX: Explicitly apply eventlet monkey-patching at the very top.
# This is crucial for gunicorn deployments to prevent conflicts with standard libraries.
import eventlet
eventlet.monkey_patch()

import os
import csv
import io
import time
from collections import defaultdict
from datetime import datetime, timezone
from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO
from twilio.rest import Client
from dotenv import load_dotenv

# Load environment variables from a .env file
load_dotenv()

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('FLASK_SECRET_KEY', 'a_secure_random_secret_key')
socketio = SocketIO(app, async_mode='eventlet', cors_allowed_origins="*")

# --- Configuration ---
TWILIO_ACCOUNT_SID = os.environ.get('TWILIO_ACCOUNT_SID')
TWILIO_AUTH_TOKEN = os.environ.get('TWILIO_AUTH_TOKEN')
TWILIO_PHONE_NUMBER = os.environ.get('TWILIO_PHONE_NUMBER')

# --- Twilio Client Initialization ---
if not all([TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_PHONE_NUMBER]):
    @app.route('/')
    def missing_credentials():
        return render_template('error.html', 
            message="""
            Twilio credentials are not configured. Please set the following 
            environment variables: TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, 
            and TWILIO_PHONE_NUMBER.
            """)
else:
    try:
        client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)

        @app.route('/')
        def index():
            # RECURSION FIX: Replaced defaultdict with a standard dictionary
            # to prevent potential recursion errors in some production environments.
            conversations = {} 
            try:
                messages = client.messages.list()
                for msg in messages:
                    other_number = msg.from_ if msg.to == TWILIO_PHONE_NUMBER else msg.to
                    
                    # RECURSION FIX: Manually check if the conversation exists before adding to it.
                    if other_number not in conversations:
                        conversations[other_number] = {'messages': [], 'unread_count': 0}

                    date_sent_iso = msg.date_sent.isoformat()
                    
                    conversations[other_number]['messages'].append({
                        'body': msg.body,
                        'from': msg.from_,
                        'to': msg.to,
                        'direction': 'inbound' if msg.direction == 'inbound' else 'outbound-api',
                        'date_sent': date_sent_iso,
                        'status': msg.status,
                    })

                for number in conversations:
                    conversations[number]['messages'].sort(key=lambda x: x['date_sent'])

            except Exception as e:
                return render_template('error.html', message=f"Error fetching messages from Twilio: {e}")

            valid_conversations = {k: v for k, v in conversations.items() if v['messages']}
            sorted_conversations = sorted(
                valid_conversations.items(),
                key=lambda item: item[1]['messages'][-1]['date_sent'],
                reverse=True
            )
            return render_template('index.html', conversations=dict(sorted_conversations))

    except Exception as e:
        @app.route('/')
        def init_error():
            return render_template('error.html', message=f"Error initializing Twilio client: {e}")

@app.route('/bulk', methods=['POST'])
def bulk_send():
    if 'csv_file' not in request.files:
        return jsonify({'error': 'No file part'}), 400
    file = request.files['csv_file']
    if file.filename == '':
        return jsonify({'error': 'No selected file'}), 400
    
    message_template = request.form.get('message_template', '')
    if not message_template:
        return jsonify({'error': 'Message template is required'}), 400

    if file and file.filename.endswith('.csv'):
        try:
            stream = io.StringIO(file.stream.read().decode("UTF8"), newline=None)
            csv_reader = csv.DictReader(stream)
            
            headers = csv_reader.fieldnames
            if 'phone' not in headers:
                 return jsonify({'error': "CSV must have a 'phone' column."}), 400

            count = 0
            for row in csv_reader:
                personalized_message = message_template
                for header in headers:
                    personalized_message = personalized_message.replace(f"{{{{{header}}}}}", row[header])
                
                to_number = row['phone']
                
                message = client.messages.create(
                    body=personalized_message, from_=TWILIO_PHONE_NUMBER, to=to_number
                )
                
                message_data = {
                    'body': message.body, 'from': TWILIO_PHONE_NUMBER, 'to': message.to,
                    'direction': 'outbound-api', 'date_sent': datetime.now(timezone.utc).isoformat(),
                    'status': message.status
                }
                socketio.emit('new_message', {'data': message_data, 'conversation_id': message.to})
                count += 1
                time.sleep(0.2) 

            return jsonify({'success': f'Successfully sent {count} messages.'})

        except Exception as e:
            return jsonify({'error': f'An error occurred: {e}'}), 500
    
    return jsonify({'error': 'Invalid file type. Please upload a CSV.'}), 400

@app.route('/sms', methods=['POST'])
def sms_webhook():
    from_number = request.form.get('From')
    to_number = request.form.get('To')
    body = request.form.get('Body')
    
    message_data = {
        'body': body, 'from': from_number, 'to': to_number,
        'direction': 'inbound', 'date_sent': datetime.now(timezone.utc).isoformat(),
        'status': 'received'
    }
    other_number = from_number if to_number == TWILIO_PHONE_NUMBER else to_number
    socketio.emit('new_message', {'data': message_data, 'conversation_id': other_number, 'unread': True})
    return '', 204

@socketio.on('send_message')
def handle_send_message(json):
    to_number = json.get('to')
    body = json.get('body')
    if not to_number or not body: return

    try:
        message = client.messages.create(body=body, from_=TWILIO_PHONE_NUMBER, to=to_number)
        message_data = {
            'body': message.body, 'from': TWILIO_PHONE_NUMBER, 'to': message.to,
            'direction': 'outbound-api', 'date_sent': datetime.now(timezone.utc).isoformat(),
            'status': message.status
        }
        socketio.emit('new_message', {'data': message_data, 'conversation_id': message.to})
    except Exception as e:
        print(f"Error sending message via Twilio: {e}")

@socketio.on('connect')
def handle_connect():
    print('Client connected')

@socketio.on('disconnect')
def handle_disconnect():
    print('Client disconnected')

if __name__ == '__main__':
    # Note: The eventlet.wsgi.server is for local development.
    # The gunicorn command in your Render config handles this in production.
    eventlet.wsgi.server(eventlet.listen(('', 5000)), app)
