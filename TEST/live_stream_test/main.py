import os
import shutil
import threading
import time
import queue
import uuid
from datetime import datetime

import cv2
import firebase_admin
import numpy as np
from deepface import DeepFace
from dotenv import load_dotenv
from firebase_admin import credentials, firestore, storage
from flask import Flask, Response, jsonify, request
from flask_cors import CORS

# Load environment variables (Try to load from backend/.env)
backend_env_path = os.path.join(os.path.dirname(__file__), '../../backend/.env')
if os.path.exists(backend_env_path):
    load_dotenv(backend_env_path)
else:
    load_dotenv()

app = Flask(__name__)
# Allow all origins for all routes
CORS(app, resources={r"/*": {"origins": "*"}})


@app.after_request
def after_request(response):
    response.headers.add('Access-Control-Allow-Origin', '*')
    response.headers.add('Access-Control-Allow-Headers',
                         'Content-Type,Authorization')
    response.headers.add('Access-Control-Allow-Methods',
                         'GET,PUT,POST,DELETE,OPTIONS')
    return response


# Initialize Firebase Admin
# Check for credentials in current dir or backend dir
cred_path = os.getenv("FIREBASE_CREDENTIALS", "serviceAccountKey.json")
if not os.path.exists(cred_path):
    backend_cred_path = os.path.join(os.path.dirname(__file__), '../../backend/serviceAccountKey.json')
    if os.path.exists(backend_cred_path):
        cred_path = backend_cred_path

storage_bucket = os.getenv("FIREBASE_STORAGE_BUCKET",
                           "iot-cctv-ede95.firebasestorage.app")  # Default placeholder

if os.path.exists(cred_path):
    try:
        cred = credentials.Certificate(cred_path)
        firebase_admin.initialize_app(cred, {
            'storageBucket': storage_bucket
        })
        db = firestore.client()
        bucket = storage.bucket()
        print(f"Firebase Admin initialized. Storage Bucket: {storage_bucket}")
    except ValueError:
        # App already initialized
        db = firestore.client()
        bucket = storage.bucket()
        print("Firebase Admin already initialized.")
else:
    print(
        f"Warning: Firebase credentials not found at {cred_path}. Database operations will fail.")
    db = None
    bucket = None


@app.route('/health', methods=['GET'])
def health():
    return jsonify({"status": "ok", "firebase": db is not None})


# Ensure faces_db exists (Check backend first)
backend_faces_db = os.path.join(os.path.dirname(__file__), '../../backend/faces_db')
if os.path.exists(backend_faces_db):
    FACES_DB_PATH = backend_faces_db
    print(f"Using Faces DB at: {FACES_DB_PATH}")
else:
    FACES_DB_PATH = "faces_db"
    if not os.path.exists(FACES_DB_PATH):
        os.makedirs(FACES_DB_PATH)
    print(f"Using local Faces DB at: {FACES_DB_PATH}")

# Global state for alert cooldowns
last_alert_times = {}
ALERT_COOLDOWN = 5  # Seconds before alerting for the same person again
ALERT_KNOWN_PERSONS = False  # Default: Don't alert for known people

# Hybrid Stream Global State
latest_frame = None
lock = threading.Lock()

# Latest Detections (Shared)
latest_detections = {
    "boxes": [],      # List of (x, y, w, h)
    "names": [],      # List of names
    "timestamp": 0    # Time of last detection
}
detection_lock = threading.Lock()

CAMERA_URL = "http://192.168.43.223:81/stream"


class VideoCapture:
    """Buffer-less Video Capture to prevent stream lag"""
    def __init__(self, name):
        self.cap = cv2.VideoCapture(name)
        self.q = queue.Queue()
        self.running = True
        t = threading.Thread(target=self._reader)
        t.daemon = True
        t.start()
        print(f"VideoCapture started for {name}")

    def _reader(self):
        while self.running:
            ret, frame = self.cap.read()
            if not ret:
                print("VideoCapture: Failed to read frame")
                time.sleep(1) # Wait before retry or break
                continue
            if not self.q.empty():
                try:
                    self.q.get_nowait()   # Discard previous (old) frame
                except queue.Empty:
                    pass
            self.q.put(frame)

    def read(self):
        return self.q.get()
    
    def release(self):
        self.running = False
        self.cap.release()


@app.route('/settings/alert-known', methods=['POST'])
def toggle_alert_known():
    global ALERT_KNOWN_PERSONS
    data = request.json
    ALERT_KNOWN_PERSONS = data.get('enabled', False)
    return jsonify({"status": "success", "enabled": ALERT_KNOWN_PERSONS})


@app.route('/settings/alert-known', methods=['GET'])
def get_alert_known():
    return jsonify({"enabled": ALERT_KNOWN_PERSONS})


def upload_image_to_storage(img):
    """Uploads numpy image to Firebase Storage and returns public URL."""
    if not bucket:
        return ""

    try:
        # Encode image to JPEG
        _, buffer = cv2.imencode('.jpg', img)
        blob_name = f"alerts/incoming/{int(time.time())}_{uuid.uuid4()}.jpg"
        blob = bucket.blob(blob_name)

        blob.upload_from_string(buffer.tobytes(), content_type='image/jpeg')
        blob.make_public()

        return blob.public_url
    except Exception as e:
        print(f"Error uploading image: {e}")
        return ""


def process_frame(img, source="manual", save_debug=False, debug_path=None):
    """
    Process a single image frame:
    1. Run Face Recognition
    2. Check Cooldown (if source is stream)
    3. Log to Firestore (ONLY IF UNKNOWN)
    Returns: dict with detection results
    """
    try:
        detected_name = "Unknown"
        confidence = 0.0
        face_detected = False

        # Pre-check: Detect if face exists before heavy recognition
        face_cascade = cv2.CascadeClassifier(
            cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        faces = face_cascade.detectMultiScale(gray, 1.1, 4)

        x, y, w, h = 0, 0, 0, 0
        
        if len(faces) == 0:
            # Save debug image as "no_face"
            if save_debug and debug_path:
                no_face_path = debug_path.replace("frame_", "NO_FACE_")
                cv2.imwrite(no_face_path, img)
                print(f"🔍 DEBUG: Saved NO FACE frame to {no_face_path}")

            return {
                "status": "success",
                "name": "Unknown",
                "message": "No face detected in frame",
                "face_detected": False,
                "box": [0, 0, 0, 0]
            }

        face_detected = True
        x, y, w, h = faces[0] # Take first face for now
        print(f"DEBUG: Face detected at {x},{y}, running recognition...")

        try:
            # Run Face Recognition with ArcFace (Most accurate model)
            # ArcFace: 99.8% accuracy, 512-dim embeddings, better with angles/lighting
            dfs = DeepFace.find(img_path=img,
                                db_path=FACES_DB_PATH,
                                model_name="ArcFace",
                                detector_backend="opencv",
                                enforce_detection=False,
                                silent=True)

            if len(dfs) > 0:
                if not dfs[0].empty:
                    match = dfs[0].iloc[0]
                    identity_path = match['identity']
                    detected_name = os.path.basename(
                        os.path.dirname(identity_path))
                    distance = match['distance']

                    # ArcFace threshold (0.40 = balanced, lower = stricter)
                    if distance > 0.40:
                        detected_name = "Unknown"
                        confidence = 0.0
                    else:
                        detected_name = os.path.basename(
                            os.path.dirname(identity_path))
                        confidence = max(0, (1 - distance) * 100)
                        print(
                            f"DEBUG: ArcFace Match: {detected_name}, Distance: {distance}")
                else:
                    print("DEBUG: DeepFace returned empty dataframe (No match found)")
            else:
                print("DEBUG: DeepFace returned no results list")

        except Exception as e:
            print(f"DeepFace find error: {e}")
            pass

        # --- Cooldown Logic ---
        if source == "stream":
            last_time = last_alert_times.get(detected_name, 0)
            if time.time() - last_time < ALERT_COOLDOWN:
                # Still return the detection info for the box, but skip alert
                 return {
                    "status": "skipped",
                    "name": detected_name,
                    "message": f"Detected {detected_name} (Cooldown)",
                    "face_detected": True,
                    "box": [int(x), int(y), int(w), int(h)]
                }

            # Update last alert time
            last_alert_times[detected_name] = time.time()

        # --- Alert Logic (Only alert if new event) ---
        should_alert = False
        alert_type = "unauthorized_access"

        if detected_name == "Unknown":
            should_alert = True
        elif ALERT_KNOWN_PERSONS:
            should_alert = True
            alert_type = "known_person_entry"

        # Log to Firestore
        if should_alert and db:
            # Upload Image
            image_url = upload_image_to_storage(img)

            alert_ref = db.collection('alerts').document()
            alert_data = {
                "cameraName": "Simulator/ESP32",
                "timestamp": firestore.SERVER_TIMESTAMP,
                "type": alert_type,
                "status": "unknown" if detected_name == "Unknown" else "known",
                "personName": detected_name,
                "details": {
                    "name": detected_name,
                    "confidence": float(confidence)
                },
                "imageUrl": image_url
            }
            alert_ref.set(alert_data)
            print(f"Alert logged with Image URL: {image_url}")

        # Save debug image
        if save_debug and debug_path:
            face_path = debug_path.replace("frame_", f"FACE_{detected_name}_")
            cv2.imwrite(face_path, img)

        return {
            "status": "alerted",
            "name": detected_name,
            "message": f"Detected {detected_name} (Alert Sent)",
            "face_detected": face_detected,
            "box": [int(x), int(y), int(w), int(h)]
        }

    except Exception as e:
        print(f"Error in detection: {e}")
        return {"error": str(e)}


def background_face_recognition(cap):
    """
    Runs in a dedicated thread.
    Continuously pulls frames from the capture queue, runs recognition,
    and updates the global 'latest_detections'.
    """
    global latest_frame
    
    print("Background Face Recognition Thread Started")
    
    while True:
        try:
            frame = cap.read()
            
            # Update the global frame for the video feed to just show immediately
            with lock:
                latest_frame = frame.copy()
            
            # Run Logic
            result = process_frame(frame.copy(), source="stream", save_debug=False)
            
            new_boxes = []
            new_names = []
            
            if result.get("face_detected", False):
                name = result.get("name", "Unknown")
                box = result.get("box", [0, 0, 0, 0])
                new_boxes.append(box)
                new_names.append(name)
            
            # Update global detections
            with detection_lock:
                latest_detections["boxes"] = new_boxes
                latest_detections["names"] = new_names
                latest_detections["timestamp"] = time.time()
                
        except Exception as e:
            print(f"Error in background thread: {e}")
            time.sleep(1)


@app.route('/register', methods=['POST'])
def register_face():
    # Only allow registration if local faces_db is writable or we want to support it here
    if 'image' not in request.files or 'name' not in request.form:
        return jsonify({"error": "Missing image or name"}), 400

    file = request.files['image']
    name = request.form['name']

    # Create directory for person
    person_dir = os.path.join(FACES_DB_PATH, name)
    if not os.path.exists(person_dir):
        os.makedirs(person_dir)

    # Save image
    filename = f"{uuid.uuid4()}.jpg"
    file_path = os.path.join(person_dir, filename)
    file.save(file_path)
    
    # Cleanup pickle files
    for pkl in ["representations_vgg_face.pkl", "representations_facenet.pkl", "representations_facenet512.pkl"]:
        pkl_path = os.path.join(FACES_DB_PATH, pkl)
        if os.path.exists(pkl_path):
            os.remove(pkl_path)

    return jsonify({"status": "success", "message": f"Registered {name}"})


def generate_frames():
    global latest_frame
    while True:
        frame_to_send = None
        
        with lock:
            if latest_frame is None:
                frame_to_send = np.zeros((480, 640, 3), dtype=np.uint8)
                cv2.putText(frame_to_send, "Connecting...", (200, 240),
                            cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 255), 2)
            else:
                frame_to_send = latest_frame.copy()

        # Overlay Detections
        # We grab the latest detection info and draw it on the current frame
        detection_info = {}
        with detection_lock:
            # Check staleness - if detection is > 1.0 seconds old, don't show it (limits stale boxes)
            if time.time() - latest_detections["timestamp"] < 1.0:
                detection_info = {
                    "boxes": list(latest_detections["boxes"]),
                    "names": list(latest_detections["names"])
                }
        
        if detection_info:
            for i, (x, y, w, h) in enumerate(detection_info.get("boxes", [])):
                name = detection_info["names"][i]
                
                # Color: Green for known, Red for Unknown (BGR)
                color = (0, 0, 255) if name == "Unknown" else (0, 255, 0)
                
                cv2.rectangle(frame_to_send, (x, y), (x + w, y + h), color, 2)
                cv2.putText(frame_to_send, name, (x, y - 10),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.9, color, 2)

        ret, buffer = cv2.imencode('.jpg', frame_to_send)
        if not ret:
            continue
            
        frame_bytes = buffer.tobytes()

        yield (b'--frame\r\n'
               b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')
        
        # Display rate: 25 FPS (40ms)
        time.sleep(0.04)


@app.route('/video_feed')
def video_feed():
    return Response(generate_frames(), mimetype='multipart/x-mixed-replace; boundary=frame')


@app.route('/detect', methods=['POST'])
def detect_endpoint():
    # Keep the old endpoint for compatibility if needed, but this script relies on stream
    return jsonify({"status": "This backend uses live stream (test mode)"})


if __name__ == '__main__':
    # Initialize Video Stream
    print(f"Attempting to connect to camera at: {CAMERA_URL}")
    
    # Start Camera Thread
    cap = VideoCapture(CAMERA_URL)
    
    # Start Background Processing Thread
    bg_thread = threading.Thread(target=background_face_recognition, args=(cap,))
    bg_thread.daemon = True
    bg_thread.start()

    port = int(os.environ.get("PORT", 5002)) # Different port for test
    print(f"Starting Test Backend on port {port}")
    app.run(host='0.0.0.0', port=port, debug=False)
