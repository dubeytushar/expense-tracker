import os
import json
import base64
from flask import Flask, request, redirect, url_for, jsonify
from google.cloud import secretmanager
from google.cloud import pubsub_v1
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
import google.oauth2.credentials

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "super-secret-development-key")

# Configuration Variables
PROJECT_ID = "shalini-test-project-7"
TOPIC_ID = "gmail-referral-triggers"
SECRET_NAME = "gmail-refresh-token"
GMAIL_LABEL = "transactions"  # The label you want to filter on

# OAuth Scope needed to read, modify (mark read) emails
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]

# Initialize GCP Clients
secret_client = secretmanager.SecretManagerServiceClient()
publisher_client = pubsub_v1.PublisherClient()

import datetime
from google.cloud import firestore
import google.generativeai as genai
import vertexai
from vertexai.generative_models import GenerativeModel

# Initialize Firestore
FIRESTORE_DATABASE = "expensetracker"
db = None
try:
    # Attempt to initialize with the named database
    test_db = firestore.Client(project=PROJECT_ID, database=FIRESTORE_DATABASE)
    # Perform a dummy read to verify Native mode access is enabled
    list(test_db.collection("expenses").limit(1).stream())
    db = test_db
    print(f"Firestore Client successfully verified Native mode with database={FIRESTORE_DATABASE}")
except Exception as e:
    print(f"Native access failed for database='{FIRESTORE_DATABASE}' ({e}). Falling back to default database.")
    db = firestore.Client(project=PROJECT_ID)

def get_gemini_response(prompt, context=None):
    """Retrieve Gemini response using configured API key or Vertex AI fallback."""
    full_prompt = prompt
    if context:
        full_prompt = f"{context}\n\nUser Question/Input: {prompt}"
        
    api_key = os.environ.get("GEMINI_API_KEY")
    if api_key:
        try:
            genai.configure(api_key=api_key)
            model = genai.GenerativeModel("gemini-3.5-flash")
            response = model.generate_content(full_prompt)
            return response.text.strip()
        except Exception as e:
            print(f"google-generativeai API call failed: {e}. Trying Vertex AI.")
            
    try:
        vertexai.init(project=PROJECT_ID, location="europe-west2")
        model = GenerativeModel("gemini-3.5-flash")
        response = model.generate_content(full_prompt)
        return response.text.strip()
    except Exception as e:
        print(f"Vertex AI API call failed: {e}")
        return "I am sorry, but I am currently unable to reach the AI model. Please verify API keys and network permissions."

def extract_transaction_from_text(text, from_header=None, subject_header=None, timestamp=None):
    """Call Gemini to intelligently extract transaction details from unstructured text, using email headers if available."""
    if timestamp:
        try:
            current_time_str = timestamp.isoformat()
        except Exception:
            current_time_str = str(timestamp)
    else:
        current_time_str = datetime.datetime.now().isoformat()
    
    extra_context = ""
    if from_header:
        extra_context += f"Message Sender/From: {from_header}\n"
    if subject_header:
        extra_context += f"Email Subject: {subject_header}\n"

    prompt = f"""
    Analyze the following text (which might be an email body, an SMS/text message, or a chat message) and extract transaction details.
    
    {extra_context}
    Input Text/Body:
    {text}
    
    You must output strictly a JSON object with the following fields:
    - amount (float: the transaction amount, or null if not found. For notifications, find the amount debited, charged, spent, or credited. Represent as a positive float)
    - currency (string: 3-letter currency code, default is INR if not specified but looks like Indian context (e.g. Rs, INR, Re), or USD/EUR/GBP/etc.)
    - merchant (string: name of the merchant, payee, or business, e.g., Starbucks, Amazon, Uber, Walmart. If it's a peer-to-peer transfer, extract the recipient's name or business. Clean up common payment-processor noise like 'MKTPLACE' or 'PTE LTD' if present)
    - category (string: choosing from: "Food & Dining", "Shopping", "Utilities", "Travel", "Entertainment", "Rent", "Salary", "Investment", "Other")
    - method (string: payment method, choosing from: "UPI", "Credit Card", "Debit Card", "Cash", "Bank Transfer", or null)
    - date (string: ISO 8601 date of transaction YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS, or current date if not specified. Current local time: {current_time_str})
    - description (string: a brief, clean description summarizing this transaction, e.g., "Spent at Starbucks via UPI" or "Charged at Amazon")
    - is_transaction (boolean: true if this text describes an actual transaction, payment, debit, credit, charge, or expense that has occurred or is being confirmed. False if it is a general statement, inquiry, conversational chat, or does not represent a financial transaction)
    
    Provide only the raw JSON output. Do not wrap it in markdown code blocks or anything else.
    """
    try:
        resp_text = get_gemini_response(prompt)
        resp_text = resp_text.strip()
        
        # Clean up any potential markdown formatting from LLM response
        if resp_text.startswith("```"):
            first_newline = resp_text.find("\n")
            if first_newline != -1:
                resp_text = resp_text[first_newline:]
            else:
                resp_text = resp_text[3:]
        if resp_text.endswith("```"):
            resp_text = resp_text[:-3]
        resp_text = resp_text.strip()
        
        return json.loads(resp_text)
    except Exception as e:
        print(f"Error parsing transaction from text: {e}")
        return {"is_transaction": False}

def get_client_config():
    """Retrieve Client ID and Client Secret from environment."""
    return {
        "web": {
            "client_id": os.environ.get("GMAIL_CLIENT_ID"),
            "client_secret": os.environ.get("GMAIL_CLIENT_SECRET"),
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    }

# ==========================================
# 1. INITIAL OAUTH FLOW (One-time Setup)
# ==========================================

@app.route("/login")
def login():
    """Step 1: Redirect user to Google OAuth consent page."""
    client_config = get_client_config()
    flow = Flow.from_client_config(client_config, scopes=SCOPES)
    
    # We must construct a fully-qualified redirect URI matching your Cloud Run service URL
    flow.redirect_uri = url_for("oauth2callback", _external=True, _scheme="https")
    
    # access_type='offline' is critical to ensure a refresh_token is returned
    # prompt='consent' forces Google to re-display the consent screen so the refresh token is re-issued
    authorization_url, state = flow.authorization_url(
        access_type="offline",
        prompt="consent"
    )
    return redirect(authorization_url)

@app.route("/oauth2callback")
def oauth2callback():
    """Step 2: Catch auth code from Google and save Refresh Token to Secret Manager."""
    client_config = get_client_config()
    flow = Flow.from_client_config(client_config, scopes=SCOPES)
    flow.redirect_uri = url_for("oauth2callback", _external=True, _scheme="https")
    
    # Exchange authorization code for tokens
    # 1. Capture the incoming URL
    auth_url = request.url

    # 2. Force it to https if it was generated as http
    if auth_url.startswith("http://"):  
        auth_url = auth_url.replace("http://", "https://", 1)

    # 3. Pass the clean HTTPS URL to fetch_token
    flow.fetch_token(authorization_response=auth_url)
    credentials = flow.credentials
    
    if not credentials.refresh_token:
        return "❌ Warning: No refresh token returned. Revoke permissions from your Google account security page and try `/login` again.", 400

    # Save the refresh token to GCP Secret Manager
    secret_path = f"projects/{PROJECT_ID}/secrets/{SECRET_NAME}/versions"
    payload = credentials.refresh_token.encode("UTF-8")
    
    secret_client.add_secret_version(
        request={"parent": f"projects/{PROJECT_ID}/secrets/{SECRET_NAME}", "payload": {"data": payload}}
    )
    
    return "🎉 Authorization successful! Refresh token has been safely stored in GCP Secret Manager.", 200

# ==========================================
# 2. PERIODIC WORKER FLOW (Triggered by Cloud Scheduler)
# ==========================================

def get_stored_refresh_token():
    """Retrieve the refresh token from Secret Manager."""
    name = f"projects/{PROJECT_ID}/secrets/{SECRET_NAME}/versions/latest"
    response = secret_client.access_secret_version(request={"name": name})
    return response.payload.data.decode("UTF-8")

@app.route("/sync", methods=["POST"])
def sync_emails():
    """Step 3: Scheduled Endpoint. Polls Gmail, extracts subject, and publishes to Pub/Sub."""
    try:
        # Retrieve tokens and build credentials object
        refresh_token = get_stored_refresh_token()
        client_config = get_client_config()["web"]
        
        creds = google.oauth2.credentials.Credentials(
            token=None,
            refresh_token=refresh_token,
            client_id=client_config["client_id"],
            client_secret=client_config["client_secret"],
            token_uri=client_config["token_uri"]
        )
        
        # Build Gmail API client (re-authenticates automatically using the refresh token)
        gmail_service = build("gmail", "v1", credentials=creds)
        
        # Search for unread emails under the specified label
        query = f"label:{GMAIL_LABEL} is:unread"
        results = gmail_service.users().messages().list(userId="me", q=query).execute()
        messages = results.get("messages", [])
        
        if not messages:
            return jsonify({"status": "success", "processed_count": 0, "message": "No new emails found."})
            
        topic_path = publisher_client.topic_path(PROJECT_ID, TOPIC_ID)
        processed_count = 0
        
        for msg_meta in messages:
            msg_id = msg_meta["id"]
            
            # 1. Fetch the full email using the msg_id you already have
            full_msg = gmail_service.users().messages().get(
                userId="me", 
                id=msg_id, 
                format='full'
            ).execute()

            # 2. Extract headers (From and Subject)
            msg_payload = full_msg.get('payload', {})
            headers = msg_payload.get('headers', [])
            email_from = ""
            email_subject = ""
            for h in headers:
                h_name = h.get('name', '').lower()
                if h_name == 'from':
                    email_from = h.get('value', '')
                elif h_name == 'subject':
                    email_subject = h.get('value', '')

            # 3. Extract the body (handling simple or multipart emails)
            body_data = ""
            if 'parts' in msg_payload:
                # Try to find plaintext first
                for part in msg_payload['parts']:
                    if part.get('mimeType') == 'text/plain':
                        body_data = part.get('body', {}).get('data', '')
                        break
                # Fallback to HTML if plaintext not found
                if not body_data:
                    for part in msg_payload['parts']:
                        if part.get('mimeType') == 'text/html':
                            body_data = part.get('body', {}).get('data', '')
                            break
            else:
                body_data = msg_payload.get('body', {}).get('data', '')
                
            # 4. Decode the base64url encoded body and construct payload
            email_body = ""
            if body_data:
                try:
                    email_body = base64.urlsafe_b64decode(body_data).decode('utf-8')
                except Exception as e:
                    print(f"Error decoding email body base64: {e}")
                    email_body = ""

            payload = {
                "msg_id": msg_id,
                "email_body": email_body,
                "from": email_from,
                "subject": email_subject,
                "source": "email"
            }

            # Your existing publish code
            data_str = json.dumps(payload)
            publisher_client.publish(topic_path, data=data_str.encode("utf-8"))
            
            # Mark the email as read (remove UNREAD label) so it doesn't get processed again
            gmail_service.users().messages().batchModify(
                userId="me",
                body={"ids": [msg_id], "removeLabelIds": ["UNREAD"]}
            ).execute()
            
            processed_count += 1
            
        return jsonify({"status": "success", "processed_count": processed_count}), 200
        
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

# ==========================================
# 3. USER INTERFACE & API ENDPOINTS
# ==========================================

from flask import render_template

@app.route("/")
def index():
    """Render the main single page web application."""
    return render_template("index.html")

@app.route("/pubsub", methods=["POST"])
def pubsub_handler():
    """Pub/Sub Push or Direct POST subscription endpoint. Consumes messages, extracts text/email, parses transaction, and saves to Firestore."""
    try:
        envelope = request.get_json()
        if not envelope:
            return "Bad Request: no JSON payload", 400
            
        payload = None
        # Support Pub/Sub Push Subscription envelope
        if isinstance(envelope, dict) and "message" in envelope:
            pubsub_message = envelope["message"]
            if "data" in pubsub_message:
                try:
                    data_bytes = base64.b64decode(pubsub_message["data"])
                    data_str = data_bytes.decode("utf-8")
                    payload = json.loads(data_str)
                except Exception as e:
                    print(f"Error decoding Pub/Sub base64 data: {e}")
                    return f"Bad Request: invalid base64 data ({e})", 400
        else:
            # Direct POST payload (useful for testing or direct SMS/webhook integration)
            payload = envelope

        if not payload:
            return "Bad Request: Empty or invalid payload", 400

        # Now extract the content to process (could be email_body, text_message, body, text, etc.)
        content = (
            payload.get("email_body")
            or payload.get("text_message")
            or payload.get("body")
            or payload.get("text")
            or payload.get("message")
        )
        
        # If payload itself is a string, use it
        if not content and isinstance(payload, str):
            content = payload
            
        if not content:
            return "OK: No message body to process", 200
            
        # Determine source (defaulting to payload source, or inferring email vs sms)
        source = payload.get("source")
        if not source:
            if "text_message" in payload or "sms" in payload or "phone" in payload:
                source = "text"
            else:
                source = "email"

        # Get optional headers for better AI extraction context
        from_header = payload.get("from")
        subject_header = payload.get("subject")

        # Call the AI agent to extract transaction info
        tx_info = extract_transaction_from_text(content, from_header=from_header, subject_header=subject_header)
        
        # If it's a valid transaction, save it
        is_tx = tx_info.get("is_transaction")
        if is_tx is None:
            # Fallback to checking if amount is not None
            is_tx = tx_info.get("amount") is not None

        if is_tx and tx_info.get("amount") is not None:
            # Save to Firestore
            amount = float(tx_info.get("amount"))
            currency = tx_info.get("currency", "INR") or "INR"
            merchant = tx_info.get("merchant", "Unknown") or "Unknown"
            category = tx_info.get("category", "Other") or "Other"
            method = tx_info.get("method", "Unknown") or "Unknown"
            
            # Parse date
            date_str = tx_info.get("date")
            try:
                tx_date = datetime.datetime.strptime(date_str[:10], "%Y-%m-%d")
            except Exception:
                tx_date = datetime.datetime.now()
                
            description = tx_info.get("description", "") or f"Parsed from {source}: {merchant}"
            
            doc_data = {
                "amount": amount,
                "currency": currency,
                "merchant": merchant,
                "category": category,
                "method": method,
                "date": tx_date, # Firestore Timestamp
                "description": description,
                "source": source,
                "raw_content": content,
                "created_at": datetime.datetime.now()
            }
            
            db.collection("expenses").add(doc_data)
            print(f"Successfully saved transaction: {merchant} - {amount} {currency} (Source: {source})")
            return f"OK: Transaction parsed and saved: {merchant} - {amount} {currency}", 200
            
        return "OK: Message processed but was not identified as a financial transaction", 200
        
    except Exception as e:
        print(f"Error in pubsub_handler: {e}")
        return f"Internal Server Error: {e}", 500

@app.route("/api/sms", methods=["POST"])
def sms_handler():
    """Handle SMS requests, call Gemini to parse transaction details, and store to Firestore."""
    try:
        payload = request.get_json()
        if not payload:
            return jsonify({"status": "error", "message": "Bad Request: missing JSON payload"}), 400
            
        sender = payload.get("sender") or payload.get("from")
        body = payload.get("body") or payload.get("body_of_sms") or payload.get("text_message") or payload.get("message") or payload.get("text")
        timestamp_val = payload.get("timestamp") or payload.get("time") or payload.get("date")

        if not body:
            return jsonify({"status": "error", "message": "Missing 'body' of SMS"}), 400

        # Parse timestamp to a datetime object if available
        tx_date = None
        if timestamp_val:
            try:
                # If numeric timestamp
                if isinstance(timestamp_val, (int, float)):
                    tx_date = datetime.datetime.fromtimestamp(timestamp_val)
                elif str(timestamp_val).replace('.', '', 1).isdigit():
                    tx_date = datetime.datetime.fromtimestamp(float(timestamp_val))
                else:
                    # try ISO format parse
                    try:
                        tx_date = datetime.datetime.fromisoformat(str(timestamp_val))
                    except Exception:
                        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
                            try:
                                tx_date = datetime.datetime.strptime(str(timestamp_val), fmt)
                                break
                            except Exception:
                                continue
            except Exception as ex:
                print(f"Error parsing timestamp {timestamp_val}: {ex}")

        # If tx_date is still None, use datetime.datetime.now()
        if not tx_date:
            tx_date = datetime.datetime.now()

        # Call the AI agent (Gemini) to extract transaction details
        tx_info = extract_transaction_from_text(body, from_header=sender, timestamp=tx_date)

        # Check if it's a valid transaction
        is_tx = tx_info.get("is_transaction")
        if is_tx is None:
            is_tx = tx_info.get("amount") is not None

        if is_tx and tx_info.get("amount") is not None:
            amount = float(tx_info.get("amount"))
            currency = tx_info.get("currency", "INR") or "INR"
            merchant = tx_info.get("merchant", "Unknown") or "Unknown"
            category = tx_info.get("category", "Other") or "Other"
            method = tx_info.get("method", "Unknown") or "Unknown"
            
            # Use the AI parsed date if valid, otherwise fallback to the request timestamp
            parsed_date_str = tx_info.get("date")
            if parsed_date_str:
                try:
                    tx_date = datetime.datetime.strptime(parsed_date_str[:10], "%Y-%m-%d")
                except Exception:
                    pass # Keep the request timestamp tx_date

            description = tx_info.get("description") or f"SMS from {sender}: {body[:30]}"
            
            doc_data = {
                "amount": amount,
                "currency": currency,
                "merchant": merchant,
                "category": category,
                "method": method,
                "date": tx_date, # Firestore Timestamp
                "description": description,
                "source": "sms",
                "raw_content": body,
                "created_at": datetime.datetime.now()
            }
            
            db.collection("expenses").add(doc_data)
            print(f"Successfully saved SMS transaction: {merchant} - {amount} {currency}")
            
            return jsonify({
                "status": "success",
                "message": f"Transaction parsed and saved: {merchant} - {amount} {currency}",
                "transaction": {
                    "merchant": merchant,
                    "amount": amount,
                    "currency": currency,
                    "category": category,
                    "method": method,
                    "date": tx_date.isoformat(),
                    "description": description,
                    "source": "sms"
                }
            }), 200
        else:
            return jsonify({
                "status": "ignored",
                "message": "SMS processed but was not identified as a financial transaction"
            }), 200

    except Exception as e:
        print(f"Error in sms_handler: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/transactions", methods=["GET"])
def get_transactions():
    """Retrieve transaction records between specified date ranges (default to last 30 days)."""
    try:
        start_date = request.args.get("start_date")
        end_date = request.args.get("end_date")
        
        query = db.collection("expenses")
        
        if start_date:
            start_dt = datetime.datetime.strptime(start_date, "%Y-%m-%d")
            query = query.where("date", ">=", start_dt)
        if end_date:
            end_dt = datetime.datetime.strptime(end_date, "%Y-%m-%d") + datetime.timedelta(days=1)
            query = query.where("date", "<", end_dt)
            
        # Standard Firestore behavior: single field range query with order by same field requires no composite index.
        docs = query.order_by("date", direction=firestore.Query.DESCENDING).stream()
        
        transactions = []
        for doc in docs:
            data = doc.to_dict()
            # Convert Firestore Timestamp to string ISO format
            if "date" in data:
                try:
                    data["date"] = data["date"].isoformat()
                except Exception:
                    pass
            if "created_at" in data:
                try:
                    data["created_at"] = data["created_at"].isoformat()
                except Exception:
                    pass
                    
            data["id"] = doc.id
            transactions.append(data)
            
        return jsonify({"status": "success", "transactions": transactions}), 200
    except Exception as e:
        print(f"Error in get_transactions: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/transactions", methods=["POST"])
def add_transaction():
    """Manually register a new transaction in the ledger."""
    try:
        data = request.get_json()
        if not data:
            return jsonify({"status": "error", "message": "Missing request body"}), 400
            
        amount = float(data.get("amount", 0))
        currency = data.get("currency", "INR") or "INR"
        merchant = data.get("merchant", "Unknown") or "Unknown"
        category = data.get("category", "Other") or "Other"
        method = data.get("method", "Unknown") or "Unknown"
        date_str = data.get("date")
        description = data.get("description", "")
        source = data.get("source", "manual")
        
        if date_str:
            try:
                tx_date = datetime.datetime.strptime(date_str[:10], "%Y-%m-%d")
            except Exception:
                tx_date = datetime.datetime.now()
        else:
            tx_date = datetime.datetime.now()
            
        doc_data = {
            "amount": amount,
            "currency": currency,
            "merchant": merchant,
            "category": category,
            "method": method,
            "date": tx_date,
            "description": description,
            "source": source,
            "created_at": datetime.datetime.now()
        }
        
        doc_ref = db.collection("expenses").add(doc_data)
        new_id = doc_ref[1].id
        doc_data["id"] = new_id
        
        # Convert datetime objects to string format for return payload
        doc_data["date"] = doc_data["date"].isoformat()
        doc_data["created_at"] = doc_data["created_at"].isoformat()
        
        return jsonify({"status": "success", "transaction": doc_data}), 201
    except Exception as e:
        print(f"Error in add_transaction: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/transactions", methods=["DELETE"])
def delete_transaction():
    """Permanently delete a transaction from the ledger."""
    try:
        id_val = request.args.get("id")
        if not id_val:
            return jsonify({"status": "error", "message": "Missing transaction id"}), 400
            
        db.collection("expenses").document(id_val).delete()
        return jsonify({"status": "success", "message": f"Successfully deleted transaction {id_val}"}), 200
    except Exception as e:
        print(f"Error in delete_transaction: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/metrics", methods=["GET"])
def get_metrics():
    """Aggregate financial metrics and spending profiles over selected dates."""
    try:
        start_date = request.args.get("start_date")
        end_date = request.args.get("end_date")
        
        query = db.collection("expenses")
        
        if start_date:
            start_dt = datetime.datetime.strptime(start_date, "%Y-%m-%d")
            query = query.where("date", ">=", start_dt)
        if end_date:
            end_dt = datetime.datetime.strptime(end_date, "%Y-%m-%d") + datetime.timedelta(days=1)
            query = query.where("date", "<", end_dt)
            
        docs = query.stream()
        
        total_spent = 0.0
        total_count = 0
        category_distribution = {}
        method_distribution = {}
        
        for doc in docs:
            data = doc.to_dict()
            amount = float(data.get("amount", 0.0))
            category = data.get("category", "Other") or "Other"
            method = data.get("method", "Unknown") or "Unknown"
            
            total_spent += amount
            total_count += 1
            
            category_distribution[category] = category_distribution.get(category, 0.0) + amount
            method_distribution[method] = method_distribution.get(method, 0.0) + amount
            
        # Find top spend metrics
        top_category = None
        top_category_spend = 0.0
        for cat, spend in category_distribution.items():
            if spend > top_category_spend:
                top_category = cat
                top_category_spend = spend
                
        top_method = None
        top_method_spend = 0.0
        for meth, spend in method_distribution.items():
            if spend > top_method_spend:
                top_method = meth
                top_method_spend = spend
                
        average_spent = total_spent / total_count if total_count > 0 else 0.0
        
        # Format outputs
        total_spent = round(total_spent, 2)
        average_spent = round(average_spent, 2)
        for cat in category_distribution:
            category_distribution[cat] = round(category_distribution[cat], 2)
        for meth in method_distribution:
            method_distribution[meth] = round(method_distribution[meth], 2)
            
        return jsonify({
            "status": "success",
            "total_spent": total_spent,
            "total_count": total_count,
            "average_spent": average_spent,
            "category_distribution": category_distribution,
            "method_distribution": method_distribution,
            "top_category": top_category,
            "top_category_spend": round(top_category_spend, 2),
            "top_method": top_method,
            "top_method_count": total_count
        }), 200
    except Exception as e:
        print(f"Error in get_metrics: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route("/api/chat", methods=["POST"])
def chat_assistant():
    """Handle conversational inquiries and real-time ledger updates using RAG."""
    try:
        data = request.get_json()
        if not data or "message" not in data:
            return jsonify({"status": "error", "message": "Missing message parameter"}), 400
            
        user_message = data["message"]
        
        # 1. Run LLM on input to check if it represents a transaction to log
        tx_info = extract_transaction_from_text(user_message)
        
        if tx_info.get("is_transaction") and tx_info.get("amount") is not None:
            # Create manual transaction entry
            amount = float(tx_info.get("amount"))
            currency = tx_info.get("currency", "INR") or "INR"
            merchant = tx_info.get("merchant", "Unknown") or "Unknown"
            category = tx_info.get("category", "Other") or "Other"
            method = tx_info.get("method", "Unknown") or "Unknown"
            
            date_str = tx_info.get("date")
            try:
                tx_date = datetime.datetime.strptime(date_str[:10], "%Y-%m-%d")
            except Exception:
                tx_date = datetime.datetime.now()
                
            description = tx_info.get("description", "") or f"Logged from Chat: {merchant}"
            
            doc_data = {
                "amount": amount,
                "currency": currency,
                "merchant": merchant,
                "category": category,
                "method": method,
                "date": tx_date,
                "description": description,
                "source": "manual",
                "created_at": datetime.datetime.now()
            }
            
            db.collection("expenses").add(doc_data)
            display_date = tx_date.strftime("%B %d, %Y")
            
            # Format custom conversational logging response
            confirmation_prompt = f"""
            You are a helpful and polite financial ledger bot.
            The user wants to record a transaction: "{user_message}"
            You have successfully saved it to their database.
            
            Transaction Data:
            - Merchant: {merchant}
            - Amount: {amount} {currency}
            - Category: {category}
            - Method: {method}
            - Date: {display_date}
            
            Provide a short, pleasant chat reply verifying that you parsed and stored this transaction. Emphasize key details. Keep it under 2 sentences.
            """
            reply = get_gemini_response(confirmation_prompt)
            
            return jsonify({
                "status": "success",
                "reply": reply,
                "transaction_logged": {
                    "merchant": merchant,
                    "amount": amount,
                    "currency": currency,
                    "category": category,
                    "method": method
                }
            }), 200
            
        # 2. RAG Flow: Perform semantic question answering based on Firestore context
        now = datetime.datetime.now()
        start_date = now - datetime.timedelta(days=90)
        
        # Pull 90 days of transactions as reference
        docs = db.collection("expenses").where("date", ">=", start_date).order_by("date", direction=firestore.Query.DESCENDING).stream()
        
        tx_list = []
        for doc in docs:
            d = doc.to_dict()
            amt = d.get("amount")
            curr = d.get("currency", "INR")
            merch = d.get("merchant", "Unknown")
            cat = d.get("category", "Other")
            meth = d.get("method", "Unknown")
            dt = d.get("date")
            dt_str = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime.datetime) else str(dt)[:10]
            desc = d.get("description", "")
            src = d.get("source", "manual")
            tx_list.append(f"- Date: {dt_str} | Merchant: {merch} | Amount: {amt} {curr} | Category: {cat} | Method: {meth} | Desc: {desc} | Source: {src}")
            
        context_str = "No transactions found in the last 90 days."
        if tx_list:
            context_str = "Below is the user's spending ledger of transactions from the last 90 days:\n" + "\n".join(tx_list)
            
        chat_prompt = f"""
        You are a highly capable and friendly personal financial advisor. You are integrated directly into an expense tracker dashboard.
        
        {context_str}
        
        Answer the user's question or message based on their ledger context above. Be precise, helpful, and reference specific amounts, categories, or trends where appropriate.
        If the user asks about calculations (e.g. sum, average), compute them accurately based on the ledger.
        If the ledger has no transactions, advise the user how they can log transactions (e.g. manually or via email syncing).
        Keep your response professional, insightful, and concise (under 2-3 paragraphs). Use bolding and bullets to make details easy to scan.
        
        User Question: {user_message}
        """
        
        reply = get_gemini_response(chat_prompt)
        return jsonify({
            "status": "success",
            "reply": reply,
            "transaction_logged": None
        }), 200
        
    except Exception as e:
        print(f"Error in chat_assistant: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))


