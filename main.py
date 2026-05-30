import os
import sqlite3
import json
import hashlib
from datetime import datetime
from flask import Flask, render_template, request, jsonify, session
import google.generativeai as genai

app = Flask(__name__)
app.secret_key = os.urandom(24).hex()

genai.configure(api_key=os.getenv("GEMINI_API_KEY", "YOUR_GEMINI_API_KEY"))
model = genai.GenerativeModel("gemini-1.5-flash")

DB_PATH = "study_partner.db"

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS subjects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            notes TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            message TEXT NOT NULL,
            timestamp TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (subject_id) REFERENCES subjects(id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS quiz_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject_id INTEGER NOT NULL,
            question TEXT NOT NULL,
            user_answer TEXT,
            correct_answer TEXT,
            is_correct INTEGER,
            timestamp TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (subject_id) REFERENCES subjects(id)
        )
    """)
    conn.commit()
    conn.close()

init_db()

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

SYSTEM_PROMPT = """You are an expert AI Study Partner. Your role is to help students learn deeply.
Rules:
1. Explain concepts simply but thoroughly
2. Give real-world examples
3. Ask follow-up questions to check understanding
4. If the user is confused, try a different explanation
5. Keep responses structured (use bullet points, sections)
6. Be encouraging and patient"""

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/register", methods=["POST"])
def register():
    data = request.json
    conn = get_db()
    try:
        hashed = hashlib.sha256(data["password"].encode()).hexdigest()
        conn.execute("INSERT INTO users (username, password) VALUES (?, ?)", (data["username"], hashed))
        conn.commit()
        return jsonify({"success": True})
    except sqlite3.IntegrityError:
        return jsonify({"success": False, "error": "Username already exists"})
    finally:
        conn.close()

@app.route("/api/login", methods=["POST"])
def login():
    data = request.json
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE username = ?", (data["username"],)).fetchone()
    conn.close()
    if user and user["password"] == hashlib.sha256(data["password"].encode()).hexdigest():
        session["user_id"] = user["id"]
        session["username"] = user["username"]
        return jsonify({"success": True})
    return jsonify({"success": False, "error": "Invalid credentials"})

@app.route("/api/logout")
def logout():
    session.clear()
    return jsonify({"success": True})

@app.route("/api/subjects", methods=["GET"])
def get_subjects():
    if "user_id" not in session:
        return jsonify([])
    conn = get_db()
    subjects = conn.execute(
        "SELECT * FROM subjects WHERE user_id = ? ORDER BY created_at DESC",
        (session["user_id"],)
    ).fetchall()
    conn.close()
    return jsonify([dict(s) for s in subjects])

@app.route("/api/subjects", methods=["POST"])
def create_subject():
    if "user_id" not in session:
        return jsonify({"error": "Not logged in"}), 401
    data = request.json
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO subjects (user_id, name, notes) VALUES (?, ?, ?)",
        (session["user_id"], data["name"], data.get("notes", ""))
    )
    conn.commit()
    subject_id = cur.lastrowid
    conn.close()
    return jsonify({"id": subject_id, "name": data["name"]})

@app.route("/api/subjects/<int:subject_id>", methods=["DELETE"])
def delete_subject(subject_id):
    if "user_id" not in session:
        return jsonify({"error": "Not logged in"}), 401
    conn = get_db()
    conn.execute("DELETE FROM subjects WHERE id = ? AND user_id = ?", (subject_id, session["user_id"]))
    conn.execute("DELETE FROM chat_history WHERE subject_id = ?", (subject_id,))
    conn.execute("DELETE FROM quiz_results WHERE subject_id = ?", (subject_id,))
    conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route("/api/chat/<int:subject_id>", methods=["GET"])
def get_chat(subject_id):
    if "user_id" not in session:
        return jsonify([])
    conn = get_db()
    messages = conn.execute(
        "SELECT * FROM chat_history WHERE subject_id = ? ORDER BY timestamp",
        (subject_id,)
    ).fetchall()
    conn.close()
    return jsonify([dict(m) for m in messages])

@app.route("/api/chat/<int:subject_id>", methods=["POST"])
def chat(subject_id):
    if "user_id" not in session:
        return jsonify({"error": "Not logged in"}), 401

    data = request.json
    user_message = data["message"]

    conn = get_db()
    subject = conn.execute("SELECT * FROM subjects WHERE id = ?", (subject_id,)).fetchone()
    history = conn.execute(
        "SELECT role, message FROM chat_history WHERE subject_id = ? ORDER BY timestamp DESC LIMIT 10",
        (subject_id,)
    ).fetchall()

    conn.execute(
        "INSERT INTO chat_history (subject_id, role, message) VALUES (?, 'user', ?)",
        (subject_id, user_message)
    )
    conn.commit()

    context = f"Subject: {subject['name']}\n"
    if subject["notes"]:
        context += f"Study Notes: {subject['notes']}\n"

    chat_history = []
    for msg in reversed(history):
        chat_history.append({"role": msg["role"], "parts": [msg["message"]]})

    try:
        chat_session = model.start_chat(history=chat_history)
        full_prompt = f"{SYSTEM_PROMPT}\n\n{context}\n\nStudent: {user_message}\nTutor:"
        response = chat_session.send_message(full_prompt)
        ai_response = response.text

        conn.execute(
            "INSERT INTO chat_history (subject_id, role, message) VALUES (?, 'model', ?)",
            (subject_id, ai_response)
        )
        conn.commit()
    except Exception as e:
        ai_response = f"Error: {str(e)}"

    conn.close()
    return jsonify({"response": ai_response, "subject": subject["name"]})


@app.route("/api/quiz/generate/<int:subject_id>", methods=["POST"])
def generate_quiz(subject_id):
    if "user_id" not in session:
        return jsonify({"error": "Not logged in"}), 401

    conn = get_db()
    subject = conn.execute("SELECT * FROM subjects WHERE id = ?", (subject_id,)).fetchone()
    history = conn.execute(
        "SELECT message FROM chat_history WHERE subject_id = ? AND role = 'model' ORDER BY timestamp DESC LIMIT 5",
        (subject_id,)
    ).fetchall()
    conn.close()

    context = f"Subject: {subject['name']}\nNotes: {subject['notes']}\n"
    if history:
        context += "Previous lessons:\n" + "\n".join([h["message"][:500] for h in history])

    prompt = f"""{SYSTEM_PROMPT}

Based on the following context, generate 5 multiple-choice quiz questions.
Context: {context}

Return ONLY valid JSON in this exact format, no other text:
{{
  "questions": [
    {{
      "question": "Question text",
      "options": ["A) option1", "B) option2", "C) option3", "D) option4"],
      "answer": "A) option1",
      "explanation": "Brief explanation"
    }}
  ]
}}"""

    try:
        response = model.generate_content(prompt)
        clean = response.text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        quiz_data = json.loads(clean)
        return jsonify(quiz_data)
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/api/quiz/submit/<int:subject_id>", methods=["POST"])
def submit_quiz(subject_id):
    if "user_id" not in session:
        return jsonify({"error": "Not logged in"}), 401

    data = request.json
    conn = get_db()
    score = 0
    total = len(data["results"])

    for r in data["results"]:
        is_correct = 1 if r["user_answer"] == r["correct_answer"] else 0
        if is_correct:
            score += 1
        conn.execute(
            "INSERT INTO quiz_results (subject_id, question, user_answer, correct_answer, is_correct) VALUES (?, ?, ?, ?, ?)",
            (subject_id, r["question"], r["user_answer"], r["correct_answer"], is_correct)
        )
    conn.commit()
    conn.close()

    return jsonify({"score": score, "total": total})


@app.route("/api/stats/<int:subject_id>")
def get_stats(subject_id):
    if "user_id" not in session:
        return jsonify({"error": "Not logged in"}), 401

    conn = get_db()
    total_questions = conn.execute(
        "SELECT COUNT(*) as c FROM quiz_results WHERE subject_id = ?", (subject_id,)
    ).fetchone()["c"]
    correct = conn.execute(
        "SELECT COUNT(*) as c FROM quiz_results WHERE subject_id = ? AND is_correct = 1", (subject_id,)
    ).fetchone()["c"]
    chat_count = conn.execute(
        "SELECT COUNT(*) as c FROM chat_history WHERE subject_id = ?", (subject_id,)
    ).fetchone()["c"]
    conn.close()

    return jsonify({
        "quizzes_taken": total_questions // 5 if total_questions else 0,
        "accuracy": round((correct / total_questions * 100), 1) if total_questions else 0,
        "messages_exchanged": chat_count,
        "questions_answered": total_questions
    })

if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)
