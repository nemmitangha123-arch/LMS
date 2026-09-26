import os
import re
from collections import Counter

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "by", "for", "from",
    "has", "have", "he", "her", "his", "in", "is", "it", "its", "of", "on",
    "or", "that", "the", "their", "there", "they", "this", "to", "was", "were",
    "will", "with", "you", "your",
})

_MAX_GEMINI_INPUT_CHARS = 12000
_MAX_EXTRACTIVE_SENTENCES = 5


def _normalize_extension(file_type, file_path):
    ext = (file_type or "").strip().lower()
    if ext and not ext.startswith("."):
        ext = f".{ext}"
    if not ext:
        ext = os.path.splitext(file_path or "")[1].lower()
    return ext


def _read_pdf_text(full_path):
    try:
        from pypdf import PdfReader
    except ImportError:
        return ""

    try:
        reader = PdfReader(full_path)
        pages = [page.extract_text() or "" for page in reader.pages]
        return "\n".join(pages).strip()
    except Exception:
        return ""


def _read_docx_text(full_path):
    try:
        from docx import Document
    except ImportError:
        return ""

    try:
        document = Document(full_path)
        return "\n".join(paragraph.text for paragraph in document.paragraphs if paragraph.text).strip()
    except Exception:
        return ""


def extract_note_text(app_root, note):
    parts = []
    title = (note.get("title") or "").strip()
    description = (note.get("description") or "").strip()
    if title:
        parts.append(title)
    if description:
        parts.append(description)

    file_path = note.get("file_path") or ""
    relative_path = file_path.lstrip("/").replace("/", os.sep)
    full_path = os.path.join(app_root, relative_path)
    extension = _normalize_extension(note.get("file_type"), file_path)

    if os.path.isfile(full_path):
        if extension == ".pdf":
            file_text = _read_pdf_text(full_path)
        elif extension == ".docx":
            file_text = _read_docx_text(full_path)
        else:
            file_text = ""
        if file_text:
            parts.append(file_text)

    combined = "\n\n".join(parts).strip()
    return re.sub(r"\s+", " ", combined)


def _split_sentences(text):
    chunks = re.split(r"(?<=[.!?])\s+", text.strip())
    return [chunk.strip() for chunk in chunks if len(chunk.strip()) > 20]


def extractive_summary(text, max_sentences=_MAX_EXTRACTIVE_SENTENCES):
    cleaned = text.strip()
    if not cleaned:
        return "No readable content was found in this note."

    sentences = _split_sentences(cleaned)
    if not sentences:
        return cleaned[:600] + ("..." if len(cleaned) > 600 else "")

    if len(sentences) <= max_sentences:
        return " ".join(sentences)

    words = re.findall(r"\b[a-zA-Z]{3,}\b", cleaned.lower())
    words = [word for word in words if word not in _STOPWORDS]
    frequencies = Counter(words)

    scored = []
    for index, sentence in enumerate(sentences):
        sentence_words = re.findall(r"\b[a-zA-Z]{3,}\b", sentence.lower())
        score = sum(frequencies.get(word, 0) for word in sentence_words if word not in _STOPWORDS)
        scored.append((score, index, sentence))

    top_sentences = sorted(scored, key=lambda item: item[0], reverse=True)[:max_sentences]
    top_sentences.sort(key=lambda item: item[1])
    return " ".join(item[2] for item in top_sentences)


def _gemini_summary(text, api_key):
    from google import genai

    prompt = (
        "Summarize the following course notes clearly and concisely for students. "
        "Use short paragraphs or bullet points.\n\n"
        f"{text[:_MAX_GEMINI_INPUT_CHARS]}"
    )
    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model="gemini-2.0-flash",
        contents=prompt,
    )
    summary = (response.text or "").strip()
    if not summary:
        raise ValueError("Gemini returned an empty summary.")
    return summary


def summarize_note_text(text, api_key=None):
    cleaned = text.strip()
    if not cleaned:
        return "No readable content was found in this note.", "extractive"

    if api_key:
        try:
            return _gemini_summary(cleaned, api_key), "gemini"
        except Exception:
            pass

    return extractive_summary(cleaned), "extractive"


def build_note_summary(app_root, note, api_key=None):
    text = extract_note_text(app_root, note)
    return summarize_note_text(text, api_key=api_key)
