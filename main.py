import os
import base64
import json
import re
import tempfile
import logging
from flask import Flask, request, jsonify
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
import yt_dlp

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# =============================================
# הגדרות - שנה רק את השורות האלה
# =============================================
SENDER_EMAIL = "yb0533176408@gmail.com"       # המייל השני שלך
SUBJECT_FILTER = "הורדה מיוטיוב"              # נושא המייל
DRIVE_FOLDER_NAME = "YouTube Downloads"        # שם התיקייה ב-Drive
# =============================================

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/drive.file",
]

def get_credentials():
    """טוען credentials מה-environment variable"""
    creds_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not creds_json:
        raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON environment variable not set")
    
    creds_info = json.loads(creds_json)
    credentials = service_account.Credentials.from_service_account_info(
        creds_info, scopes=SCOPES
    )
    
    # impersonate the Gmail user
    delegated_credentials = credentials.with_subject(
        os.environ.get("GMAIL_USER_EMAIL")
    )
    return delegated_credentials


def get_or_create_drive_folder(drive_service):
    """מוצא או יוצר תיקייה ב-Drive"""
    query = f"name='{DRIVE_FOLDER_NAME}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    results = drive_service.files().list(q=query, fields="files(id, name)").execute()
    files = results.get("files", [])
    
    if files:
        return files[0]["id"]
    
    # יצירת תיקייה חדשה
    folder_metadata = {
        "name": DRIVE_FOLDER_NAME,
        "mimeType": "application/vnd.google-apps.folder",
    }
    folder = drive_service.files().create(body=folder_metadata, fields="id").execute()
    logger.info(f"Created Drive folder: {DRIVE_FOLDER_NAME}")
    return folder["id"]


def extract_youtube_urls(text):
    """מוצא את כל קישורי YouTube בטקסט"""
    pattern = r'(https?://(?:www\.)?(?:youtube\.com/watch\?v=|youtu\.be/)[\w\-\_\?\=\&]+)'
    urls = re.findall(pattern, text)
    return list(set(urls))  # מסיר כפילויות


def download_youtube_video(url, output_dir):
    """מוריד סרטון YouTube ב-1080p"""
    ydl_opts = {
        "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]",
        "outtmpl": os.path.join(output_dir, "%(title)s.%(ext)s"),
        "merge_output_format": "mp4",
        "quiet": False,
        "no_warnings": False,
    }
    
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title", "video")
        filename = ydl.prepare_filename(info)
        # וודא שהסיומת היא mp4
        if not filename.endswith(".mp4"):
            filename = os.path.splitext(filename)[0] + ".mp4"
        return filename, title


def upload_to_drive(drive_service, file_path, folder_id):
    """מעלה קובץ ל-Google Drive"""
    file_name = os.path.basename(file_path)
    file_metadata = {
        "name": file_name,
        "parents": [folder_id],
    }
    media = MediaFileUpload(file_path, mimetype="video/mp4", resumable=True)
    
    file = drive_service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id, webViewLink",
    ).execute()
    
    # הגדר הרשאות צפייה לכל מי שיש לו קישור
    drive_service.permissions().create(
        fileId=file["id"],
        body={"type": "anyone", "role": "reader"},
    ).execute()
    
    return file["id"], file["webViewLink"]


def send_email(gmail_service, to_email, subject, body):
    """שולח מייל"""
    message_text = f"To: {to_email}\nSubject: {subject}\nContent-Type: text/plain; charset=utf-8\n\n{body}"
    encoded = base64.urlsafe_b64encode(message_text.encode("utf-8")).decode("utf-8")
    
    gmail_service.users().messages().send(
        userId="me",
        body={"raw": encoded}
    ).execute()


def get_email_body(gmail_service, message_id):
    """מוציא את גוף המייל"""
    message = gmail_service.users().messages().get(
        userId="me", id=message_id, format="full"
    ).execute()
    
    headers = message["payload"].get("headers", [])
    subject = ""
    sender = ""
    
    for header in headers:
        if header["name"].lower() == "subject":
            subject = header["value"]
        if header["name"].lower() == "from":
            sender = header["value"]
    
    # חפש את גוף המייל
    body = ""
    payload = message["payload"]
    
    if "parts" in payload:
        for part in payload["parts"]:
            if part["mimeType"] == "text/plain":
                data = part["body"].get("data", "")
                body = base64.urlsafe_b64decode(data).decode("utf-8", errors="ignore")
                break
    elif "body" in payload:
        data = payload["body"].get("data", "")
        if data:
            body = base64.urlsafe_b64decode(data).decode("utf-8", errors="ignore")
    
    return subject, sender, body, message_id


@app.route("/", methods=["POST"])
def pubsub_handler():
    """מקבל התראות Pub/Sub מ-Gmail"""
    try:
        envelope = request.get_json()
        if not envelope or "message" not in envelope:
            return jsonify({"error": "Invalid Pub/Sub message"}), 400
        
        # פענח את ההודעה
        pubsub_message = envelope["message"]
        data = base64.urlsafe_b64decode(pubsub_message.get("data", "")).decode("utf-8")
        notification = json.loads(data)
        
        email_address = notification.get("emailAddress")
        history_id = notification.get("historyId")
        
        logger.info(f"Got notification for {email_address}, historyId: {history_id}")
        
        # בנה credentials
        creds = get_credentials()
        gmail_service = build("gmail", "v1", credentials=creds)
        drive_service = build("drive", "v3", credentials=creds)
        
        # קרא את ההיסטוריה החדשה
        history_result = gmail_service.users().history().list(
            userId="me",
            startHistoryId=history_id,
            historyTypes=["messageAdded"],
        ).execute()
        
        messages_to_process = []
        for history_item in history_result.get("history", []):
            for msg in history_item.get("messagesAdded", []):
                messages_to_process.append(msg["message"]["id"])
        
        if not messages_to_process:
            return jsonify({"status": "no new messages"}), 200
        
        # עבד כל מייל חדש
        folder_id = get_or_create_drive_folder(drive_service)
        
        for msg_id in messages_to_process:
            subject, sender, body, _ = get_email_body(gmail_service, msg_id)
            
            logger.info(f"Processing email - From: {sender}, Subject: {subject}")
            
            # בדוק אם המייל מהכתובת הנכונה ועם הנושא הנכון
            if SENDER_EMAIL not in sender:
                logger.info(f"Skipping - sender {sender} doesn't match {SENDER_EMAIL}")
                continue
            
            if SUBJECT_FILTER not in subject:
                logger.info(f"Skipping - subject '{subject}' doesn't contain '{SUBJECT_FILTER}'")
                continue
            
            # מצא קישורי YouTube
            youtube_urls = extract_youtube_urls(body)
            
            if not youtube_urls:
                logger.info("No YouTube URLs found in email")
                send_email(
                    gmail_service,
                    SENDER_EMAIL,
                    "❌ לא נמצאו קישורי YouTube",
                    f"קיבלתי את המייל שלך אבל לא מצאתי קישורי YouTube.\n\nתוכן המייל:\n{body}"
                )
                continue
            
            # הורד כל סרטון
            for url in youtube_urls:
                logger.info(f"Downloading: {url}")
                
                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        # הורד
                        file_path, video_title = download_youtube_video(url, tmp_dir)
                        logger.info(f"Downloaded: {video_title}")
                        
                        # העלה ל-Drive
                        file_id, drive_link = upload_to_drive(drive_service, file_path, folder_id)
                        logger.info(f"Uploaded to Drive: {drive_link}")
                        
                        # שלח מייל חזרה
                        send_email(
                            gmail_service,
                            SENDER_EMAIL,
                            f"✅ הסרטון מוכן: {video_title}",
                            f"הסרטון הורד והועלה ל-Drive בהצלחה!\n\n"
                            f"📹 שם: {video_title}\n"
                            f"🔗 קישור מקורי: {url}\n"
                            f"📁 קישור ל-Drive: {drive_link}\n\n"
                            f"הסרטון נמצא בתיקייה '{DRIVE_FOLDER_NAME}' ב-Drive שלך."
                        )
                        logger.info(f"Sent success email for: {video_title}")
                
                except Exception as e:
                    logger.error(f"Error processing {url}: {e}")
                    send_email(
                        gmail_service,
                        SENDER_EMAIL,
                        f"❌ שגיאה בהורדת סרטון",
                        f"אירעה שגיאה בהורדת הסרטון:\n{url}\n\nשגיאה: {str(e)}"
                    )
        
        return jsonify({"status": "ok"}), 200
    
    except Exception as e:
        logger.error(f"Error in pubsub_handler: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "healthy"}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
