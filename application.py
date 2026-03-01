import os
import requests

from flask import jsonify
from flask import Flask, session, render_template, request, redirect, url_for
from flask_session import Session
from sqlalchemy import create_engine, text
from sqlalchemy.orm import scoped_session, sessionmaker
from flask import jsonify

app = Flask(__name__)

# Check for environment variable
if not os.getenv("DATABASE_URL"):
    raise RuntimeError("DATABASE_URL is not set")

# Configure session to use filesystem
app.config["SESSION_PERMANENT"] = False
app.config["SESSION_TYPE"] = "filesystem"
Session(app)

# Set up database
engine = create_engine(os.getenv("DATABASE_URL"))
db = scoped_session(sessionmaker(bind=engine))

GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"

def get_google_book_data(isbn):
    try:
        res = requests.get(
    "https://www.googleapis.com/books/v1/volumes",
    params={
        "q": f"isbn:{isbn}",
        "key": os.getenv("GOOGLE_BOOKS_KEY")
    }
)

        data = res.json()

        if data.get("totalItems", 0) == 0:
            return None, None, None, None, None, None

        volume = data["items"][0]["volumeInfo"]

        avg = volume.get("averageRating")
        count = volume.get("ratingsCount")
        description = volume.get("description")
        publishedDate = volume.get("publishedDate")

        isbn10 = None
        isbn13 = None

        if "industryIdentifiers" in volume:
            for identifier in volume["industryIdentifiers"]:
                if identifier["type"] == "ISBN_10":
                    isbn10 = identifier["identifier"]
                if identifier["type"] == "ISBN_13":
                    isbn13 = identifier["identifier"]

        return avg, count, description, publishedDate, isbn10, isbn13

    except Exception as e:
        print("Google API error:", e)
        return None, None, None, None, None, None


def gemini_summarize(text_to_summarize: str):
    api_key = os.getenv("GEMINI_API_KEY")

    # If no key or no description, return fallback
    if not api_key or not text_to_summarize:
        return _fallback_summary(text_to_summarize)

    url = (
        f"https://generativelanguage.googleapis.com/"
        f"v1beta/models/gemini-2.0-flash:generateContent?key={api_key}"
    )

    prompt = f"Summarize this text in less than 50 words:\n\n{text_to_summarize}"
    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    try:
        r = requests.post(url, json=payload, timeout=15)

        # If quota exceeded, use fallback summary
        if r.status_code == 429:
            return _fallback_summary(text_to_summarize)

        if r.status_code != 200:
            return _fallback_summary(text_to_summarize)

        data = r.json()

        candidates = data.get("candidates", [])
        if not candidates:
            return _fallback_summary(text_to_summarize)

        parts = candidates[0].get("content", {}).get("parts", [])
        if not parts:
            return _fallback_summary(text_to_summarize)

        summary = parts[0].get("text")

        # Safety trim to 50 words max
        words = summary.split()
        if len(words) > 50:
            summary = " ".join(words[:50]) + "..."

        return summary

    except Exception:
        return _fallback_summary(text_to_summarize)


def _fallback_summary(text: str):
    """
    Simple local summary:
    returns first 45 words to guarantee under 50 words.
    """
    if not text:
        return None

    words = text.split()
    if len(words) <= 45:
        return text

    return " ".join(words[:45]) + "..."

@app.route("/")
def index():
    return redirect(url_for("login"))



@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        return render_template("register.html")

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "").strip()

    if not username or not password:
        return render_template("register.html", error="Username and password required.")

    # Check if username exists
    existing = db.execute(
        text("SELECT id FROM users WHERE username = :u"),
        {"u": username}
    ).fetchone()

    if existing:
        return render_template("register.html", error="Username already taken.")

    # Insert user
    db.execute(
        text("INSERT INTO users (username, password) VALUES (:u, :p)"),
        {"u": username, "p": password}
    )
    db.commit()

    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    session.clear()

    if request.method == "GET":
        return render_template("login.html")

    username = request.form.get("username", "").strip()
    password = request.form.get("password", "").strip()

    user = db.execute(
        text("SELECT id, password FROM users WHERE username = :u"),
        {"u": username}
    ).fetchone()

    if user is None or user.password != password:
        return render_template("login.html", error="Invalid username or password.")

    session["user_id"] = user.id
    return redirect(url_for("search"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def require_login():
    return session.get("user_id") is not None


@app.route("/search", methods=["GET", "POST"])
def search():
    if not require_login():
        return redirect(url_for("login"))

    if request.method == "GET":
        return render_template("search.html")

    q = request.form.get("q", "").strip()
    if not q:
        return render_template("search.html", error="Enter a search term.")

    like = f"%{q}%"
    books = db.execute(
        text("""
            SELECT isbn, title, author, year
            FROM books
            WHERE isbn ILIKE :like
               OR title ILIKE :like
               OR author ILIKE :like
            ORDER BY title
            LIMIT 50
        """),
        {"like": like}
    ).fetchall()

    return render_template("search.html", books=books, q=q)


@app.route("/book/<string:isbn>", methods=["GET", "POST"])
def book(isbn):
    if not require_login():
        return redirect(url_for("login"))

    # Book from local DB
    book_row = db.execute(
        text("SELECT isbn, title, author, year FROM books WHERE isbn = :isbn"),
        {"isbn": isbn}
    ).fetchone()

    if book_row is None:
        return "Book not found", 404

    # Handle review submission
    if request.method == "POST":
        rating = request.form.get("rating", "").strip()
        review_text = request.form.get("review_text", "").strip()

        if not rating.isdigit():
            return render_template("book.html", book=book_row, error="Rating must be a number from 1 to 5.")

        rating_int = int(rating)
        if rating_int < 1 or rating_int > 5:
            return render_template("book.html", book=book_row, error="Rating must be between 1 and 5.")

        if not review_text:
            return render_template("book.html", book=book_row, error="Review text cannot be empty.")

        db.execute(
            text("""
                INSERT INTO reviews (user_id, isbn, rating, review_text)
                VALUES (:uid, :isbn, :rating, :txt)
            """),
            {"uid": session["user_id"], "isbn": isbn, "rating": rating_int, "txt": review_text}
        )
        db.commit()
        return redirect(url_for("book", isbn=isbn))

    # Fetch reviews + usernames
    reviews = db.execute(
        text("""
            SELECT r.rating, r.review_text, r.created_at, u.username
            FROM reviews r
            JOIN users u ON u.id = r.user_id
            WHERE r.isbn = :isbn
            ORDER BY r.created_at DESC
        """),
        {"isbn": isbn}
    ).fetchall()

    # Local review stats
    stats = db.execute(
        text("""
            SELECT COUNT(*) AS review_count, AVG(rating)::float AS avg_rating
            FROM reviews
            WHERE isbn = :isbn
        """),
        {"isbn": isbn}
    ).fetchone()

    # Google Books + Gemini
    g_avg, g_cnt, description, publishedDate, isbn10, isbn13 = get_google_book_data(isbn)
    print("DESC LENGTH:", 0 if not description else len(description))
    summarized = gemini_summarize(description) if description else None

    return render_template(
        "book.html",
        book=book_row,
        reviews=reviews,
        local_review_count=stats.review_count,
        local_avg_rating=stats.avg_rating,
        google_averageRating=g_avg,
        google_ratingsCount=g_cnt,
        publishedDate=publishedDate,
        isbn10=isbn10,
        isbn13=isbn13,
        description=description,
        summarizedDescription=summarized
    )


@app.route("/api/<string:isbn>")
def api(isbn):

    # Check if book exists in local DB
    book = db.execute(
        text("SELECT title, author FROM books WHERE isbn = :isbn"),
        {"isbn": isbn}
    ).fetchone()

    if book is None:
        return jsonify({"error": "ISBN not found"}), 404

    # Local review stats
    stats = db.execute(
        text("""
            SELECT COUNT(*) AS review_count,
                   AVG(rating)::float AS average_rating
            FROM reviews
            WHERE isbn = :isbn
        """),
        {"isbn": isbn}
    ).fetchone()

    # Google Books data
    g_avg, g_cnt, description, publishedDate, isbn10, isbn13 = get_google_book_data(isbn)

    summarized = gemini_summarize(description) if description else None

    return jsonify({
        "title": book.title,
        "author": book.author,
        "publishedDate": publishedDate,
        "ISBN_10": isbn10,
        "ISBN_13": isbn13,
        "reviewCount": stats.review_count,
        "averageRating": g_avg,
        "description": description,
        "summarizedDescription": summarized
    })