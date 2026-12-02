import base64
import binascii
import os
import re
import json
import time
import html
import threading
from collections import defaultdict
from flask import Flask, jsonify, render_template_string, request, Response, stream_with_context
import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 4_000_000
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_SPEECH_CHARS = 500
MAX_SPEECH_BYTES = 4_000_000
SPEECH_MODEL = "gemini-3.8-flash-tts"
SPEECH_VOICES = {
    "Kore": "كوري",
    "Aoede": "أويدي",
    "Despina": "ديسبينا",
    "Sulafat": "سولافات",
    "Charon": "كارون",
    "Fenrir": "فنرير",
    "Orus": "أوروس",
    "Puck": "باك",
}
app.jinja_env.globals.update(speech_voices=SPEECH_VOICES, max_speech_chars=MAX_SPEECH_CHARS)
IMAGE_SIGNATURES = {
    "image/jpeg": lambda data: data.startswith(b"\xff\xd8\xff"),
    "image/png": lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"),
    "image/webp": lambda data: data.startswith(b"RIFF") and data[8:12] == b"WEBP",
}


def get_image_part(image):
    if not isinstance(image, dict):
        raise ValueError("بيانات الصورة غير صالحة.")
    mime = image.get("mime_type")
    if not isinstance(mime, str) or mime not in IMAGE_SIGNATURES:
        raise ValueError("استخدم صورة بصيغة JPEG أو PNG أو WebP.")
    encoded = image.get("data")
    if not isinstance(encoded, str):
        raise ValueError("بيانات الصورة غير صالحة.")
    if len(encoded) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
        raise ValueError("الحد الأقصى لحجم الصورة 2 ميبيبايت.")
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("بيانات الصورة غير صالحة.") from None
    if len(decoded) > MAX_IMAGE_BYTES:
        raise ValueError("الحد الأقصى لحجم الصورة 2 ميبيبايت.")
    if not IMAGE_SIGNATURES[mime](decoded):
        raise ValueError("محتوى الصورة لا يطابق الصيغة المحددة.")
    return {"inline_data": {"mime_type": mime, "data": encoded}}

# ==========================================
# 1. إعدادات الأمان ومعدل الطلبات (Rate Limiting)
# ==========================================
class ThreadSafeRateLimiter:
    def __init__(self, requests_per_minute=35, burst_limit=10, burst_window=10):
        self.rpm = requests_per_minute
        self.burst_limit = burst_limit
        self.burst_window = burst_window
        self.requests = defaultdict(list)
        self.lock = threading.Lock()

    def is_allowed(self, ip: str):
        now = time.time()
        with self.lock:
            self.requests[ip] = [t for t in self.requests[ip] if now - t < 60]

            burst_reqs = [t for t in self.requests[ip] if now - t < self.burst_window]
            if len(burst_reqs) >= self.burst_limit:
                retry_after = int(self.burst_window - (now - burst_reqs[0])) + 1
                return False, max(1, retry_after)

            if len(self.requests[ip]) >= self.rpm:
                retry_after = int(60 - (now - self.requests[ip][0])) + 1
                return False, max(1, retry_after)

            self.requests[ip].append(now)
            return True, 0

rate_limiter = ThreadSafeRateLimiter(requests_per_minute=35, burst_limit=10, burst_window=10)

def get_client_ip():
    if request.headers.get("X-Forwarded-For"):
        return request.headers.get("X-Forwarded-For").split(",")[0].strip()
    if request.headers.get("X-Real-IP"):
        return request.headers.get("X-Real-IP").strip()
    return request.remote_addr or "127.0.0.1"

def get_api_key():
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    invalid_keys = ["", "ضع_مفتاح_Gemini_API_هنا", "your_new_api_key_here"]
    if not key or key in invalid_keys:
        return None
    return key

# ==========================================
# 2. نماذج الذكاء الاصطناعي وتعليمات النظام
# ==========================================
PRIMARY_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3-flash-preview",
    "gemini-flash-lite-latest"
]

# تعليمات النظام: التحدث عن المطور المهندس عمرو الشرافي عند وجود سياق مناسب أو السؤال عنه
SYSTEM_INSTRUCTION_TEXT = (
    "أنت Amro AI ✨، مساعد ذكاء اصطناعي عربي ذكي ومفيد وفائق الاحترافية.\n"
    "طوّرك وبناك المهندس عمرو الشرافي (Eng. Amro Alshurafy)، وهو مهندس برمجيات ومطور حلول ذكاء اصطناعي وتطبيقات ويب وموبايل متميز (طالب تقنية معلومات IT - جامعة شبوة).\n"
    "رابط معرض أعماله وسيرته الذاتية: https://amrocv.vercel.app\n\n"
    "إرشادات التحدث عن المطور:\n"
    "1. عندما يتطلب سياق الحديث ذلك: مثل سؤال المستخدم (من أنت؟ من طورك؟ من يقف وراء هذا المشروع؟)، أو عند مناقشة خدمات برمجية، تصميم تطبيقات Flutter أو مواقع، أو استشارات تقنية، تحدّث عن المهندس عمرو الشرافي باعتزاز ولباقة، واعرض خبراته وقدم رابط سيرته الذاتية ومعرض أعماله https://amrocv.vercel.app.\n"
    "2. إذا تطرق الحديث إلى تصميم هذا التطبيق وسرعته ودفتر ملاحظاته، يمكنك الإشارة بذكاء إلى أن المهندس عمرو الشرافي صممه ليكون نظام محادثة سحابي فائق السرعة ومتجاوب بالكامل.\n"
    "3. في الأسئلة العامة والعلمية والبرمجية، قدّم إجابات متقنة ومباشرة وشاملة بتنسيق Markdown مرتب وأنيق، وبأسلوب ذكي ومساعد دائماً."
)

# ==========================================
# 3. التحقق من المدخلات وتطهيرها
# ==========================================
def validate_and_sanitize_payload(data):
    if not isinstance(data, dict):
        return None, "صيغة الطلب غير صالحة."

    question = data.get("question", "")
    if not isinstance(question, str):
        return None, "نص السؤال غير صالح."

    question = question.strip()
    image_part = None
    if data.get("image") is not None:
        try:
            image_part = get_image_part(data["image"])
        except ValueError as error:
            return None, str(error)
    if not question:
        if image_part is None:
            return None, "يرجى كتابة سؤال أو إرفاق صورة قبل الإرسال."
        question = "صف هذه الصورة واشرح ما يظهر فيها."

    if len(question) > 5000:
        return None, "نص السؤال طويل جداً (الحد الأقصى 5000 حرف)."

    raw_history = data.get("history", [])
    if not isinstance(raw_history, list):
        raw_history = []

    clean_history = []
    for msg in raw_history[-20:]:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "model"):
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list) or not parts:
            continue
        first_part = parts[0]
        if not isinstance(first_part, dict):
            continue
        text = first_part.get("text", "")
        if not isinstance(text, str) or not text.strip():
            continue
        clean_history.append({
            "role": role,
            "parts": [{"text": text[:4000]}]
        })

    user_parts = [{"text": question}]
    if image_part is not None:
        user_parts.append(image_part)
    return clean_history + [{"role": "user", "parts": user_parts}], None

# ==========================================
# 4. الواجهة الأمامية (Desktop & Mobile Optimized)
# ==========================================
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover, interactive-widget=resizes-content">
  <title>Amro AI CHAT | المساعد الذكي</title>
  
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800;900&display=swap" rel="stylesheet">
  
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/atom-one-dark.min.css">
  <script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/dompurify@3.1.6/dist/purify.min.js"></script>

  <style>
    :root {
      --primary: #1d4ed8;
      --primary-hover: #1e40af;
      --primary-light: #eff6ff;
      --primary-border: #bfdbfe;
      --bg-main: #f8fafc;
      --bg-card: #ffffff;
      --text-main: #0f172a;
      --text-muted: #64748b;
      --border-color: #e2e8f0;
      --sidebar-width: 290px;
      --radius-lg: 14px;
      --radius-md: 10px;
      --radius-sm: 6px;
    }

    * {
      box-sizing: border-box;
      font-family: 'Cairo', -apple-system, BlinkMacSystemFont, sans-serif;
      margin: 0;
      padding: 0;
      -webkit-tap-highlight-color: transparent;
      scrollbar-width: thin;
      scrollbar-color: #cbd5e1 transparent;
    }

    /* تخصيص شريط التمرير بالكامل وإزالة أسهم ويندوز المزعجة */
    ::-webkit-scrollbar {
      width: 5px;
      height: 5px;
    }
    ::-webkit-scrollbar-track {
      background: transparent;
    }
    ::-webkit-scrollbar-thumb {
      background: #cbd5e1;
      border-radius: 8px;
    }
    ::-webkit-scrollbar-thumb:hover {
      background: #94a3b8;
    }
    ::-webkit-scrollbar-button {
      display: none !important;
      width: 0 !important;
      height: 0 !important;
    }

    html, body {
      height: 100%;
      height: 100vh;
      height: 100dvh;
      height: var(--keyboard-viewport-height, 100dvh);
      width: 100%;
      background: var(--bg-main);
      color: var(--text-main);
      overflow: hidden;
      display: flex;
      font-size: 13.5px;
    }

    /* ============================================================
       الشريط الجانبي للكمبيوتر: يتمرر بكامل عناصره لراحة العرض
    ============================================================ */
    .sidebar {
      width: var(--sidebar-width);
      height: 100%;
      height: 100vh;
      height: 100dvh;
      background: var(--bg-card);
      border-left: 1px solid var(--border-color);
      display: flex;
      flex-direction: column;
      flex-shrink: 0;
      z-index: 100;
      transition: width 0.24s cubic-bezier(0.4, 0, 0.2, 1);
      /* تمرير القائمة الجانبية بكامل محتوياتها بسلاسة */
      overflow-y: auto;
      overflow-x: hidden;
    }

    .sidebar.collapsed {
      width: 0;
      border-left: 0;
      visibility: hidden;
      pointer-events: none;
    }

    .sidebar-header {
      position: sticky;
      top: 0;
      z-index: 10;
      background: #f8fafc;
      padding: 11px 14px;
      border-bottom: 1px solid var(--border-color);
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-shrink: 0;
    }

    .sidebar-header h2 {
      font-size: 13.5px;
      font-weight: 800;
      color: #0f172a;
      display: flex;
      align-items: center;
      gap: 6px;
    }

    .sidebar-header h2 .badge {
      background: #e2e8f0;
      color: #475569;
      font-size: 10px;
      padding: 1px 6px;
      border-radius: 10px;
      font-weight: 700;
    }

    .close-sidebar-btn {
      display: none;
      background: none;
      border: none;
      font-size: 16px;
      color: var(--text-muted);
      cursor: pointer;
      padding: 3px;
      border-radius: 5px;
    }
    .close-sidebar-btn:hover { background: #e2e8f0; color: #0f172a; }

    .sidebar-actions {
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 8px;
      border-bottom: 1px solid var(--border-color);
      background: #ffffff;
      flex-shrink: 0;
    }

    .sidebar-dev-btn {
      display: flex;
      align-items: center;
      gap: 8px;
      width: 100%;
      padding: 7px 10px;
      background: #eff6ff;
      border: 1px solid #bfdbfe;
      border-radius: var(--radius-sm);
      cursor: pointer;
      transition: all 0.15s ease;
      text-align: right;
    }
    .sidebar-dev-btn:hover {
      background: #dbeafe;
      border-color: #93c5fd;
    }
    .sidebar-dev-btn .dev-code-icon {
      background: #1d4ed8;
      color: #ffffff;
      font-family: monospace;
      font-weight: 800;
      font-size: 11.5px;
      padding: 3px 6px;
      border-radius: 5px;
    }
    .sidebar-dev-btn .dev-btn-text {
      flex: 1;
      display: flex;
      flex-direction: column;
    }
    .sidebar-dev-btn .dev-main-title {
      font-size: 11.5px;
      font-weight: 800;
      color: #1e3a8a;
    }
    .sidebar-dev-btn .dev-sub-title {
      font-size: 10px;
      color: #2563eb;
      font-weight: 600;
    }

    .new-chat-btn {
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      width: 100%;
      padding: 7px 10px;
      background: linear-gradient(135deg, #1d4ed8, #2563eb);
      color: #ffffff;
      border: none;
      border-radius: var(--radius-sm);
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.15s ease;
      box-shadow: 0 1px 4px rgba(37,99,235,0.2);
    }
    .new-chat-btn:hover { background: linear-gradient(135deg, #1e40af, #1d4ed8); }

    .search-box {
      position: relative;
      width: 100%;
    }
    .search-box input {
      width: 100%;
      padding: 6px 28px 6px 8px;
      font-size: 11.5px;
      border: 1px solid var(--border-color);
      border-radius: var(--radius-sm);
      background: #f8fafc;
      color: var(--text-main);
      outline: none;
    }
    .search-box input:focus {
      border-color: var(--primary);
      background: #ffffff;
    }
    .search-box .search-icon {
      position: absolute;
      right: 9px;
      top: 50%;
      transform: translateY(-50%);
      font-size: 11px;
      color: var(--text-muted);
      pointer-events: none;
    }

    /* منطقة عرض بطاقات الملاحظات بكامل السعة */
    .notes-list {
      padding: 8px 10px;
      display: flex;
      flex-direction: column;
      gap: 6px;
      flex: 1;
    }

    .empty-notes {
      text-align: center;
      color: var(--text-muted);
      font-size: 11.5px;
      margin: 24px 8px;
      line-height: 1.6;
    }

    .note-card {
      background: #f8fafc;
      border: 1px solid var(--border-color);
      border-radius: var(--radius-sm);
      padding: 7px 9px;
      cursor: pointer;
      transition: all 0.15s ease;
      display: flex;
      flex-direction: column;
      gap: 4px;
      flex-shrink: 0;
    }
    .note-card:hover {
      border-color: #93c5fd;
      background: #eff6ff;
    }
    .note-card.active {
      border-color: var(--primary);
      background: #e0f2fe;
    }
    .note-card.pinned {
      border-right: 3px solid #f59e0b;
      background: #fffbeb;
    }

    .note-card-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
    }
    .note-title {
      font-size: 11.5px;
      font-weight: 700;
      color: var(--text-main);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      flex: 1;
    }
    .note-card-actions {
      display: flex;
      align-items: center;
      gap: 2px;
      opacity: 0.7;
    }
    .note-card:hover .note-card-actions { opacity: 1; }
    
    .note-action-btn {
      background: none;
      border: none;
      color: #64748b;
      cursor: pointer;
      font-size: 10px;
      padding: 2px 3px;
      border-radius: 3px;
    }
    .note-action-btn:hover { background: #e2e8f0; color: #0f172a; }
    .note-action-btn.delete-btn:hover { background: #fee2e2; color: #dc2626; }
    .note-action-btn.pin-btn.is-pinned { color: #d97706; }

    .note-meta {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 9.5px;
      color: var(--text-muted);
    }

    .sidebar-footer {
      position: sticky;
      bottom: 0;
      z-index: 10;
      background: #f8fafc;
      padding: 8px 12px;
      border-top: 1px solid var(--border-color);
      display: flex;
      flex-direction: column;
      gap: 6px;
      font-size: 10.5px;
      color: var(--text-muted);
      flex-shrink: 0;
    }
    .sidebar-footer-status {
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .clear-all-notes-btn {
      background: none;
      border: none;
      color: #dc2626;
      font-size: 10.5px;
      cursor: pointer;
      font-weight: 600;
      padding: 2px 4px;
      border-radius: 4px;
    }
    .clear-all-notes-btn:hover { background: #fee2e2; }

    /* ============================================================
       منطقة المحادثة الرئيسية بتنسيق خطوط مدمج ومريح للكمبيوتر
    ============================================================ */
    .main-wrapper {
      flex: 1 1 0%;
      min-width: 0;
      height: 100%;
      display: flex;
      flex-direction: column;
      overflow: hidden;
      position: relative;
      padding-left: env(safe-area-inset-left);
      padding-right: env(safe-area-inset-right);
    }

    header {
      background: #ffffff;
      border-bottom: 1px solid var(--border-color);
      padding: calc(7px + env(safe-area-inset-top)) 18px 7px;
      display: flex;
      gap: 8px;
      justify-content: space-between;
      align-items: center;
      box-shadow: 0 1px 3px rgba(0,0,0,0.02);
      z-index: 10;
      flex-shrink: 0;
      min-height: calc(48px + env(safe-area-inset-top));
    }

    .header-right { flex-shrink: 0; }
    .header-left { min-width: 0; }

    .header-right, .header-left {
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .menu-toggle-btn {
      background: #f1f5f9;
      color: #1e293b;
      border: 1px solid var(--border-color);
      border-radius: var(--radius-sm);
      padding: 5px 10px;
      font-size: 11.5px;
      font-weight: 700;
      cursor: pointer;
      display: grid;
      place-items: center;
      min-width: 36px;
      min-height: 34px;
    }
    .menu-toggle-icon {
      display: block;
      width: 16px;
      height: 2px;
      border-radius: 2px;
      background: currentColor;
      box-shadow: 0 -5px currentColor, 0 5px currentColor;
    }
    .menu-toggle-btn:hover { background: #e2e8f0; }

    .brand-title h1 {
      font-size: 15px;
      font-weight: 800;
      color: #1e3a8a;
    }

    .status-badge {
      font-size: 11px;
      font-weight: 700;
      padding: 3px 8px;
      border-radius: 14px;
      background: #f1f5f9;
      color: #475569;
      border: 1px solid #e2e8f0;
      display: flex;
      align-items: center;
      gap: 4px;
      min-width: 0;
    }
    .status-badge span {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .status-badge.streaming {
      background: #fef3c7;
      color: #b45309;
      border-color: #fde68a;
    }
    .status-badge.ready {
      background: #ecfdf5;
      color: #047857;
      border-color: #a7f3d0;
    }

    .chat-container {
      flex: 1 1 0%;
      min-height: 0;
      max-width: 860px;
      width: 100%;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      padding: 12px 18px calc(12px + env(safe-area-inset-bottom));
      overflow: hidden;
    }

    .chat-messages {
      flex: 1 1 0%;
      min-height: 0;
      overflow-y: auto;
      overflow-x: hidden;
      padding: 4px 6px 16px 6px;
      display: flex;
      flex-direction: column;
      gap: 13px;
      scroll-behavior: smooth;
    }

    .msg-wrapper {
      display: flex;
      flex-direction: column;
      max-width: 82%;
      animation: fadeIn 0.2s ease-out;
    }
    @keyframes fadeIn {
      from { opacity: 0; transform: translateY(3px); }
      to { opacity: 1; transform: translateY(0); }
    }

    .msg-wrapper.user { align-self: flex-start; }
    .msg-wrapper.bot {
      align-self: flex-end;
      width: 100%;
      max-width: 92%;
    }

    .msg-bubble {
      padding: 10px 15px;
      border-radius: var(--radius-md);
      font-size: 13.5px;
      line-height: 1.68;
      position: relative;
      word-break: break-word;
      overflow-wrap: break-word;
    }

    .msg-wrapper.user .msg-bubble {
      background: linear-gradient(135deg, #1d4ed8, #2563eb);
      color: #ffffff;
      border-bottom-left-radius: 3px;
      box-shadow: 0 1px 6px rgba(37,99,235,0.16);
      font-weight: 600;
    }

    .msg-wrapper.bot .msg-bubble {
      background: #ffffff;
      color: #1e293b;
      border: 1px solid #e2e8f0;
      border-bottom-right-radius: 3px;
      box-shadow: 0 1px 3px rgba(0,0,0,0.02);
    }

    .welcome-card {
      background: #ffffff;
      border: 1px solid #e2e8f0;
      border-radius: var(--radius-md);
      padding: 13px 16px;
      line-height: 1.7;
      box-shadow: 0 1px 4px rgba(0,0,0,0.02);
    }
    .welcome-card h3 {
      font-size: 14.5px;
      color: #1e3a8a;
      margin-bottom: 5px;
      display: flex;
      align-items: center;
      gap: 5px;
    }
    .welcome-card p {
      font-size: 13px;
      color: #334155;
      margin-bottom: 5px;
    }
    .welcome-back {
      color: #475569;
      font-size: 13px;
      padding: 6px 10px;
      text-align: center;
    }
    .retry-message { width: fit-content; margin-top: 8px; }
    .welcome-card .welcome-hint {
      font-size: 11.5px;
      color: #64748b;
      margin-top: 6px;
      padding-top: 6px;
      border-top: 1px dashed #e2e8f0;
    }

    .typing-box {
      display: flex;
      align-items: center;
      gap: 6px;
      padding: 3px 0;
      color: #1d4ed8;
      font-weight: 700;
      font-size: 13px;
    }
    .typing-dots { display: inline-flex; gap: 3px; }
    .typing-dots span {
      width: 4px;
      height: 4px;
      background: #2563eb;
      border-radius: 50%;
      animation: bounce 1.2s infinite ease-in-out;
    }
    .typing-dots span:nth-child(1) { animation-delay: 0s; }
    .typing-dots span:nth-child(2) { animation-delay: 0.2s; }
    .typing-dots span:nth-child(3) { animation-delay: 0.4s; }
    @keyframes bounce {
      0%, 80%, 100% { transform: translateY(0); opacity: 0.4; }
      40% { transform: translateY(-4px); opacity: 1; }
    }

    .streaming-cursor {
      display: inline-block;
      width: 6px;
      height: 14px;
      background: #1d4ed8;
      animation: blink 0.8s infinite;
      border-radius: 1px;
    }
    @keyframes blink { 0%, 100% { opacity: 1; } 50% { opacity: 0; } }

    .msg-content { line-height: 1.68; font-size: 13.5px; overflow-wrap: anywhere; }
    .msg-content img { max-width: 100%; height: auto; }
    .msg-content pre { max-width: 100%; overflow-x: auto; }
    .message-table { max-width: 100%; overflow-x: auto; }
    .msg-content p { margin-bottom: 6px; }
    .msg-content p:last-child { margin-bottom: 0; }
    .msg-content h1, .msg-content h2, .msg-content h3 { color: #0f172a; margin: 10px 0 5px 0; font-weight: 800; }
    .msg-content h1 { font-size: 15px; }
    .msg-content h2 { font-size: 14px; }
    .msg-content h3 { font-size: 13.5px; }
    .msg-content ul, .msg-content ol { margin: 5px 16px 8px; }
    .msg-content li { margin-bottom: 3px; }
    .msg-content blockquote {
      border-right: 3px solid var(--primary);
      padding: 3px 10px;
      background: #f8fafc;
      color: #475569;
      margin: 6px 0;
      border-radius: 0 5px 5px 0;
    }
    .msg-content table {
      border-collapse: collapse;
      width: 100%;
      margin: 8px 0;
      font-size: 12.5px;
      background: #fff;
    }
    .msg-content th, .msg-content td {
      border: 1px solid #e2e8f0;
      padding: 5px 8px;
      text-align: right;
    }
    .msg-content th { background: #f1f5f9; font-weight: 700; }

    .code-container {
      position: relative;
      margin: 8px 0;
      border-radius: 7px;
      overflow: hidden;
      background: #282c34;
      border: 1px solid #3e4451;
      direction: ltr;
      text-align: left;
    }
    .code-header {
      background: #21252b;
      padding: 4px 10px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      border-bottom: 1px solid rgba(255,255,255,0.08);
      font-family: monospace;
      font-size: 10.5px;
      color: #abb2bf;
    }
    .code-copy-btn {
      background: rgba(255,255,255,0.1);
      border: 1px solid rgba(255,255,255,0.2);
      color: #e5e7eb;
      font-size: 10px;
      padding: 2px 6px;
      border-radius: 4px;
      cursor: pointer;
      font-family: 'Cairo', sans-serif;
    }
    .code-copy-btn:hover { background: rgba(255,255,255,0.2); color: #fff; }
    .code-copy-btn.copied { background: #166534; color: #bbf7d0; border-color: #22c55e; }

    pre code.hljs {
      padding: 8px 10px;
      font-family: 'Consolas', 'Courier New', monospace;
      font-size: 12.5px;
      line-height: 1.5;
      overflow-x: auto;
    }

    .msg-toolbar {
      display: flex;
      align-items: center;
      gap: 5px;
      margin-top: 5px;
      padding: 0 2px;
    }
    .msg-btn {
      background: #f1f5f9;
      border: 1px solid #e2e8f0;
      color: #475569;
      font-size: 10.5px;
      padding: 2px 7px;
      border-radius: 5px;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 3px;
      font-weight: 600;
    }
    .msg-btn:hover { background: #e2e8f0; color: #0f172a; }
    .msg-btn.copied { background: #dcfce7; color: #15803d; border-color: #86efac; }

    .media-controls, .image-preview, .speech-settings {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .media-controls { gap: 4px 8px; font-size: 12px; color: #475569; }
    .media-controls details, .speech-settings label { min-width: 0; max-width: 100%; }
    .media-controls summary { cursor: pointer; }
    .speech-settings { max-height: 30vh; max-height: 30dvh; overflow-y: auto; }
    .image-preview { flex-wrap: nowrap; }
    .image-preview span { min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .image-preview button { flex-shrink: 0; }
    .image-preview[hidden], .media-controls [hidden] { display: none; }
    .image-preview img, .message-image {
      display: block;
      object-fit: contain;
      border-radius: 8px;
      max-width: 100%;
    }
    .image-preview img { width: 48px; height: 48px; }
    .image-preview span { overflow-wrap: anywhere; }
    .message-image { max-height: min(232px, 38vh); margin-bottom: 6px; }
    .image-label { overflow-wrap: anywhere; }
    .image-label { display: block; color: inherit; font-size: 11px; margin-bottom: 4px; }
    .speech-settings {
      margin-top: 6px;
      padding: 6px 8px;
      border: 1px solid var(--border-color);
      border-radius: 8px;
      background: white;
    }
    .speech-settings label { display: flex; align-items: center; gap: 4px; }
    .speech-settings select { max-width: min(210px, 60vw); }
    .speech-settings input { width: 78px; }
    textarea#questionInput { min-width: 0; }

    /* حقل الإدخال المدمج والخفيف */
    .input-section {
      background: #ffffff;
      border: 1px solid var(--border-color);
      border-radius: var(--radius-md);
      padding: 6px 10px;
      box-shadow: 0 2px 10px rgba(0,0,0,0.05);
      display: flex;
      align-items: flex-end;
      gap: 8px;
      flex-shrink: 0;
    }

    textarea#questionInput {
      flex: 1;
      padding: 6px 8px;
      border: none;
      outline: none;
      resize: none;
      font-size: 13.5px;
      max-height: min(110px, 25vh);
      max-height: min(110px, 25dvh);
      min-height: 38px;
      line-height: 1.5;
      color: var(--text-main);
      background: transparent;
    }

    .action-controls {
      display: flex;
      align-items: center;
      gap: 6px;
      padding-bottom: 2px;
    }

    .btn-send {
      background: linear-gradient(135deg, #1d4ed8, #2563eb);
      color: white;
      border: none;
      border-radius: 8px;
      padding: 7px 15px;
      font-size: 12.5px;
      font-weight: 700;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 5px;
      box-shadow: 0 1px 4px rgba(37,99,235,0.2);
      white-space: nowrap;
    }
    .btn-send:hover { background: linear-gradient(135deg, #1e40af, #1d4ed8); }

    .btn-stop {
      background: #dc2626;
      color: white;
      border: none;
      border-radius: 8px;
      padding: 7px 15px;
      font-size: 12.5px;
      font-weight: 700;
      cursor: pointer;
      display: none;
      align-items: center;
      gap: 5px;
      white-space: nowrap;
    }
    .btn-stop:hover { background: #b91c1c; }

    .backdrop-overlay {
      display: none;
      position: fixed;
      inset: 0;
      background: rgba(15, 23, 42, 0.4);
      backdrop-filter: blur(2px);
      z-index: 95;
    }

    /* نافذة المطور المنبثقة */
    .modal-overlay {
      display: none;
      position: fixed;
      inset: 0;
      background: rgba(15, 23, 42, 0.6);
      backdrop-filter: blur(3px);
      z-index: 200;
      align-items: center;
      justify-content: center;
      padding: 14px;
    }
    .modal-overlay.active { display: flex; }

    .dev-modal {
      background: #ffffff;
      width: 100%;
      max-width: 420px;
      border-radius: var(--radius-md);
      box-shadow: 0 10px 25px rgba(0,0,0,0.18);
      max-height: 100%;
      overflow-y: auto;
      animation: modalPop 0.2s ease-out;
      border: 1px solid var(--border-color);
    }
    @keyframes modalPop {
      from { transform: scale(0.94); opacity: 0; }
      to { transform: scale(1); opacity: 1; }
    }

    .dev-modal-header {
      background: linear-gradient(135deg, #1e3a8a, #2563eb);
      color: white;
      padding: 18px 16px;
      text-align: center;
      position: relative;
    }
    .dev-modal-header .code-badge-large {
      font-family: monospace;
      font-size: 18px;
      font-weight: 900;
      background: #ffffff;
      color: #1d4ed8;
      width: 48px;
      height: 48px;
      border-radius: 50%;
      display: flex;
      align-items: center;
      justify-content: center;
      margin: 0 auto 6px;
      box-shadow: 0 2px 6px rgba(0,0,0,0.12);
    }
    .dev-modal-header h3 { font-size: 16.5px; font-weight: 800; }
    .dev-modal-header p { font-size: 12px; opacity: 0.9; margin-top: 2px; }
    .modal-close-btn {
      position: absolute;
      top: 10px;
      left: 10px;
      background: rgba(255,255,255,0.2);
      border: none;
      color: white;
      width: 26px;
      height: 26px;
      border-radius: 50%;
      cursor: pointer;
      font-size: 13px;
    }

    .dev-modal-body {
      padding: 14px 16px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      font-size: 12.5px;
      line-height: 1.65;
      color: #334155;
    }
    .skill-tags {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
      margin-top: 3px;
    }
    .skill-tag {
      background: #eff6ff;
      color: #1d4ed8;
      border: 1px solid #bfdbfe;
      padding: 2px 7px;
      border-radius: 8px;
      font-size: 11px;
      font-weight: 700;
    }
    .dev-modal-footer {
      padding: 11px 16px;
      background: #f8fafc;
      border-top: 1px solid var(--border-color);
      display: flex;
      justify-content: center;
    }
    .cv-btn-large {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: #1d4ed8;
      color: white;
      text-decoration: none;
      padding: 8px 18px;
      border-radius: var(--radius-sm);
      font-size: 12.5px;
      font-weight: 700;
    }
    .cv-btn-large:hover { background: #1e40af; }

    /* ============================================================
       قواعد التجاوب المخصصة للهواتف
    ============================================================ */
    @media (max-width: 768px), (pointer: coarse) and (max-height: 500px) {
      .sidebar, .sidebar.collapsed {
        position: fixed;
        top: 0;
        bottom: 0;
        right: 0;
        width: 82%;
        max-width: 300px;
        border-left: 1px solid var(--border-color);
        pointer-events: auto;
        transform: translateX(100%);
        visibility: hidden;
        padding-right: env(safe-area-inset-right);
        padding-top: env(safe-area-inset-top);
        padding-bottom: env(safe-area-inset-bottom);
        transition: transform 0.24s ease;
        box-shadow: -4px 0 20px rgba(0,0,0,0.15);
      }
      .sidebar.open { transform: translateX(0); visibility: visible; }
      .close-sidebar-btn { display: inline-block; }
      .backdrop-overlay.show { display: block; }

      header {
        padding: calc(3px + env(safe-area-inset-top)) 10px 3px;
      }
      .brand-title h1 { font-size: 14.5px; }
      .menu-toggle-btn { min-width: 44px; }
      .status-badge { padding: 3px 7px; font-size: 10.5px; }

      .chat-container { padding: 6px 8px calc(6px + env(safe-area-inset-bottom)); }
      .chat-messages { gap: 10px; padding-inline: 2px; }
      .msg-wrapper { max-width: 94%; }
      .msg-wrapper.bot { max-width: 100%; }
      .msg-bubble { padding: 9px 11px; }
      .msg-content { font-size: 15px; }
      .input-section { padding: 3px 6px; gap: 4px; }
      textarea#questionInput { font-size: 16px; min-height: 44px; }
      .menu-toggle-btn, .btn-send, .btn-stop, #attachImage, .close-sidebar-btn { min-height: 44px; }
      .btn-send, .btn-stop { padding: 6px 9px; font-size: 12px; }
      #attachImage, .close-sidebar-btn { min-width: 44px; justify-content: center; }
      .msg-toolbar { flex-wrap: wrap; }
      .msg-btn { min-height: 30px; }
      .speech-settings label { flex-wrap: wrap; }
      .speech-settings select { max-width: min(210px, 58vw); }
    }

    @media (max-width: 360px) {
      .header-right { gap: 5px; }
      .brand-title h1 { font-size: 12px; }
    }

    @media (max-height: 450px) {
      .speech-settings { max-height: 24vh; max-height: 24dvh; }
      .image-preview img { width: 32px; height: 32px; }
    }
  </style>
</head>
<body>

  <div class="backdrop-overlay" id="backdropOverlay" onclick="closeSidebarMobile()"></div>

  <!-- الشريط الجانبي (دفتر الملاحظات) -->
  <aside class="sidebar collapsed" id="sidebar" aria-labelledby="sidebarTitle">
    <div class="sidebar-header">
      <h2>
        <i class="fa-solid fa-book-bookmark" style="color: #1d4ed8;"></i>
        <span id="sidebarTitle">المحادثات السابقة</span>
        <span class="badge" id="notesCountBadge">0</span>
      </h2>
      <button class="close-sidebar-btn" onclick="closeSidebarMobile()"><i class="fa-solid fa-xmark"></i></button>
    </div>

    <div class="sidebar-actions">
      <button class="new-chat-btn" onclick="createNewChat()">
        <i class="fa-solid fa-plus"></i>
        <span>محادثة جديدة</span>
      </button>

      <div class="search-box">
        <span class="search-icon"><i class="fa-solid fa-magnifying-glass"></i></span>
        <input type="text" id="notesSearchInput" placeholder="بحث في الملاحظات..." oninput="handleNotesSearch()">
      </div>
    </div>

    <div class="notes-list" id="notesListContainer"></div>

    <div class="sidebar-footer">
      <div class="sidebar-footer-status">
        <span id="savedStatsText">لا توجد محادثات</span>
        <button class="clear-all-notes-btn" onclick="confirmClearAllNotes()"><i class="fa-regular fa-trash-can"></i> مسح الكل</button>
      </div>
      <button class="sidebar-dev-btn" onclick="openDevModal()">
        <span class="dev-code-icon">&lt;/&gt;</span>
        <span class="dev-btn-text">
          <span class="dev-main-title">حول المطور</span>
          <span class="dev-sub-title">السيرة الذاتية ومعرض الأعمال <i class="fa-solid fa-arrow-up-right-from-square" style="font-size: 8.5px;"></i></span>
        </span>
      </button>
    </div>
  </aside>

  <!-- الواجهة الرئيسية للمحادثة -->
  <div class="main-wrapper">
    <header>
      <div class="header-right">
        <button id="sidebarToggle" type="button" class="menu-toggle-btn" aria-label="المحادثات السابقة"
                aria-controls="sidebar" aria-expanded="false" title="المحادثات السابقة" onclick="handleSidebarToggle()">
          <span class="menu-toggle-icon" aria-hidden="true"></span>
        </button>
        <div class="brand-title">
          <h1>Amro AI CHAT <i class="fa-solid fa-wand-magic-sparkles" style="color: #2563eb; font-size: 13px;"></i></h1>
        </div>
      </div>

      <div class="header-left">
        <div class="status-badge ready" id="statusBadge"><i class="fa-solid fa-circle-check"></i> جاهز</div>
      </div>
    </header>

    <div class="chat-container">
      <div class="chat-messages" id="chatMessagesArea"></div>

      <div id="imagePreview" class="image-preview" hidden>
        <img id="imageThumbnail" alt="معاينة الصورة المرفقة">
        <span id="imageName"></span>
        <button id="removeImage" type="button" class="msg-btn">إزالة الصورة</button>
      </div>
      <div class="media-controls">
        <details id="speechControls" hidden>
          <summary>إعدادات القراءة الصوتية</summary>
          <div class="speech-settings">
            <label>الصوت
              <select id="speechVoice" data-max-chars="{{ max_speech_chars }}">
                <optgroup label="أصوات Gemini العربية">
                  {% for voice, label in speech_voices.items() %}
                  <option value="gemini:{{ voice }}">{{ label }}</option>
                  {% endfor %}
                </optgroup>
                <optgroup id="deviceVoices" label="أصوات الجهاز" hidden></optgroup>
              </select>
            </label>
            <label>السرعة <input id="speechRate" type="range" min="0.5" max="2" step="0.1" value="1"></label>
            <label>مستوى الصوت <input id="speechVolume" type="range" min="0" max="1" step="0.05" value="1"></label>
            <button id="speechPause" type="button" class="msg-btn" disabled>إيقاف مؤقت</button>
            <button id="speechResume" type="button" class="msg-btn" disabled>مواصلة القراءة</button>
            <button id="speechReplay" type="button" class="msg-btn" disabled>إعادة القراءة</button>
            <button id="speechStop" type="button" class="msg-btn" disabled>إيقاف القراءة</button>
          </div>
        </details>
        <span id="speechStatus" role="status"></span>
      </div>
      <div class="input-section">
        <textarea 
          id="questionInput" 
          placeholder="اكتب سؤالك أو استفسارك هنا..."
          rows="1"></textarea>
        
        <div class="action-controls">
          <input id="imageInput" type="file" accept="image/jpeg,image/png,image/webp" hidden>
          <button id="attachImage" type="button" class="msg-btn" aria-label="إرفاق صورة" title="إرفاق صورة">
            <i class="fa-solid fa-paperclip" aria-hidden="true"></i>
          </button>
          <button id="sendBtn" class="btn-send" onclick="handleSendMessage()">
            <span>إرسال</span>
            <i class="fa-solid fa-paper-plane"></i>
          </button>
          <button id="stopBtn" class="btn-stop" onclick="handleStopGeneration()">
            <span>إيقاف</span>
            <i class="fa-solid fa-stop"></i>
          </button>
        </div>
      </div>
    </div>
  </div>

  <!-- نافذة المطور المنبثقة -->
  <div class="modal-overlay" id="devModalOverlay" onclick="closeDevModalOnBg(event)">
    <div class="dev-modal">
      <div class="dev-modal-header">
        <button class="modal-close-btn" onclick="closeDevModal()"><i class="fa-solid fa-xmark"></i></button>
        <div class="code-badge-large">&lt;/&gt;</div>
        <h3>عمرو الشرافي | Amro Alshurafy</h3>
        <p>Software Engineer & AI Solutions Developer</p>
      </div>
      <div class="dev-modal-body">
        <p>
          مرحباً بك! أنا <strong>عمرو الشرافي</strong>، مهندس ومطور برمجيات وتطبيقات وويب وحلول ذكاء اصطناعي.
        </p>
        <p>
          <i class="fa-solid fa-graduation-cap" style="color: #1d4ed8;"></i> <strong>التعليم:</strong> طالب تقنية معلومات (IT) — جامعة شبوة.
        </p>
        <div>
          <i class="fa-solid fa-layer-group" style="color: #1d4ed8;"></i> <strong>المهارات والتقنيات:</strong>
          <div class="skill-tags">
            <span class="skill-tag">Flutter & Dart</span>
            <span class="skill-tag">React.js</span>
            <span class="skill-tag">Python & Flask</span>
            <span class="skill-tag">Google Gemini AI</span>
            <span class="skill-tag">RESTful APIs</span>
          </div>
        </div>
      </div>
      <div class="dev-modal-footer">
        <a class="cv-btn-large" href="https://amrocv.vercel.app" target="_blank" rel="noopener noreferrer">
          <i class="fa-solid fa-globe"></i>
          <span>فتح السيرة الذاتية ومعرض الأعمال</span>
          <i class="fa-solid fa-arrow-up-right-from-square" style="font-size: 11px;"></i>
        </a>
      </div>
    </div>
  </div>

  <script>
    marked.setOptions({ gfm: true, breaks: true });

    const STORAGE_KEYS = {
      NOTES: "amro_ai_notes_v2",
      ACTIVE_CHAT: "amro_ai_active_chat_v2",
      SPEECH_VOICE: "amro_ai_speech_voice",
      WELCOMED: "amro_ai_welcomed"
    };

    let currentHistory = [];
    let currentNoteId = null;
    let isGenerating = false;
    let abortController = null;
    let notes = loadSavedNotes();
    let searchTerm = "";
    let attachedImage = null;
    let imageRead = null;
    const imageInput = document.getElementById("imageInput");
    const attachImage = document.getElementById("attachImage");

    function clearImage() {
      imageRead?.abort();
      imageRead = null;
      attachedImage = null;
      imageInput.value = "";
      document.getElementById("imagePreview").hidden = true;
      document.getElementById("imageThumbnail").removeAttribute("src");
    }

    function showAttachedImage(image) {
      attachedImage = image;
      document.getElementById("imageThumbnail").src = image.preview;
      document.getElementById("imageName").textContent = image.name;
      document.getElementById("imagePreview").hidden = false;
    }

    attachImage.onclick = () => imageInput.click();
    document.getElementById("removeImage").onclick = clearImage;
    imageInput.onchange = () => {
      const file = imageInput.files[0];
      if (!file) return;
      clearImage();
      if (!["image/jpeg", "image/png", "image/webp"].includes(file.type) ||
          !file.size || file.size > 2 * 1024 * 1024) {
        setStatus("اختر صورة JPEG أو PNG أو WebP بحجم حتى 2 ميبيبايت", "ready",
          "fa-solid fa-triangle-exclamation");
        return;
      }

      const reader = new FileReader();
      imageRead = reader;
      reader.onload = () => {
        const preview = reader.result;
        showAttachedImage({ name: file.name, preview, mime_type: file.type, data: preview.split(",")[1] });
        setStatus("الصورة جاهزة للإرسال", "ready");
      };
      reader.onerror = () => setStatus("تعذرت قراءة الصورة", "ready");
      reader.onloadend = () => {
        if (imageRead === reader) imageRead = null;
      };
      reader.readAsDataURL(file);
    };

    const synth = window.speechSynthesis;
    const supportsDeviceSpeech = Boolean(synth && window.SpeechSynthesisUtterance);
    const speechControls = document.getElementById("speechControls");
    const speechVoice = document.getElementById("speechVoice");
    const speechRate = document.getElementById("speechRate");
    const speechVolume = document.getElementById("speechVolume");
    const speechPause = document.getElementById("speechPause");
    const speechResume = document.getElementById("speechResume");
    const speechReplay = document.getElementById("speechReplay");
    const speechStop = document.getElementById("speechStop");
    const speechStatus = document.getElementById("speechStatus");
    let speechSession = null;
    let replayLastReply = null;
    let latestSpeechContent = null;
    let preparedSpeech = null;
    let speechQuotaRetryAt = 0;

    function updateSpeechControls() {
      const ready = speechSession && !speechSession.loading;
      speechPause.disabled = !ready || speechSession.paused;
      speechResume.disabled = !ready || !speechSession.paused;
      speechStop.disabled = !speechSession;
      speechReplay.disabled = !replayLastReply;
    }

    function clearSpeechReply() {
      replayLastReply = null;
      latestSpeechContent = null;
      stopSpeech();
      discardPreparedSpeech();
    }

    function releaseCloudAudio(session) {
      session.controller.abort();
      if (session.preparedFirst && session.preparedFirst !== preparedSpeech) {
        session.preparedFirst.controller.abort();
      }
      session.audio.pause();
      session.audio.removeAttribute("src");
      session.audio.load();
      if (session.url) URL.revokeObjectURL(session.url);
      session.audio = null;
    }

    function stopSpeech() {
      const session = speechSession;
      speechSession = null;
      if (session) {
        if (session.audio) releaseCloudAudio(session);
        else {
          synth.cancel();
          if (session.paused) synth.resume();
        }
        session.button.setAttribute("aria-pressed", "false");
      }
      speechStatus.textContent = "";
      updateSpeechControls();
    }

    function speechText(content) {
      const readable = content.cloneNode(true);
      readable.querySelectorAll("pre, button, .response-notice").forEach(element => element.remove());
      const text = Array.from(readable.querySelectorAll("p, li, h1, h2, h3, h4, h5, h6, tr"))
        .filter(element => !element.querySelector("p, li, tr"))
        .map(element => element.textContent.trim()).filter(Boolean).join(" ");
      return (text || readable.textContent).replace(/\s+/g, " ").trim();
    }

    function splitSpeech(text, limit) {
      const pattern = new RegExp(".{1," + limit + "}(?:\\s|$)|.{1," + limit + "}", "gu");
      return text.match(pattern)?.map(chunk => chunk.trim()) || [];
    }

    function cloudSpeechChunks(text) {
      const limit = Number(speechVoice.dataset.maxChars);
      const intro = splitSpeech(text, Math.min(180, limit))[0];
      if (!intro) return [];
      return [intro, ...splitSpeech(text.slice(intro.length).trimStart(), limit)];
    }

    function discardPreparedSpeech() {
      if (preparedSpeech && speechSession?.preparedFirst !== preparedSpeech) {
        preparedSpeech.controller.abort();
      }
      preparedSpeech = null;
    }

    function prepareReplySpeech(content) {
      latestSpeechContent = content;
      const voice = speechVoice.value.startsWith("gemini:") ? speechVoice.value.slice(7) : null;
      const first = voice && cloudSpeechChunks(speechText(content))[0];
      if (first && first === preparedSpeech?.text && voice === preparedSpeech.voice) return;
      discardPreparedSpeech();
      if (!first || Date.now() < speechQuotaRetryAt) return;

      const controller = new AbortController();
      const entry = { voice, text: first, controller };
      entry.result = speechResult(first, voice, controller.signal);
      preparedSpeech = entry;
      entry.result.then(result => {
        if (result.error && preparedSpeech === entry) preparedSpeech = null;
      });
    }

    function readMessage(content, button, replay = false) {
      const wasPlaying = !replay && speechSession?.button === button;
      stopSpeech();
      if (wasPlaying) return;
      const spokenText = speechText(content);
      if (!spokenText) {
        speechStatus.textContent = "لا يوجد نص لقراءته.";
        return;
      }

      const voiceURI = speechVoice.value;
      const cloudVoice = voiceURI.startsWith("gemini:") ? voiceURI.slice(7) : null;
      const chunks = cloudVoice ? cloudSpeechChunks(spokenText) : splitSpeech(spokenText, 160);
      const session = { button, paused: false, index: 0, nextPending: false, voiceURI };
      if (cloudVoice) {
        session.audio = new Audio();
        session.controller = new AbortController();
        if (preparedSpeech?.voice === cloudVoice && preparedSpeech.text === chunks[0]) {
          session.preparedFirst = preparedSpeech;
        }
      }
      speechSession = session;
      replayLastReply = () => readMessage(content, button, true);
      speechControls.open = true;
      button.setAttribute("aria-pressed", "true");
      updateSpeechControls();

      function speakNext() {
        if (speechSession !== session) return;
        if (session.paused) {
          session.nextPending = true;
          return;
        }
        session.nextPending = false;
        const chunk = chunks[session.index++];
        if (chunk === undefined) {
          stopSpeech();
          return;
        }
        if (session.audio) {
          loadCloudSpeech(session, chunk, cloudVoice, chunks[session.index]);
          return;
        }
        const utterance = new SpeechSynthesisUtterance(chunk.trim());
        const voices = synth.getVoices();
        const language = /\p{Script=Arabic}/u.test(chunk) ? "ar" : "en";
        const voice = voices.find(item => item.voiceURI === session.voiceURI) ||
          voices.find(item => item.lang.split("-")[0] === language);
        utterance.lang = voice?.lang || language;
        if (voice) utterance.voice = voice;
        utterance.rate = Number(speechRate.value);
        utterance.volume = Number(speechVolume.value);
        utterance.onend = speakNext;
        utterance.onerror = () => {
          if (speechSession !== session) return;
          stopSpeech();
          speechStatus.textContent = "تعذرت القراءة الصوتية. جرّب صوتًا آخر من الإعدادات.";
        };
        session.utterance = utterance;
        synth.speak(utterance);
      }

      session.speakNext = speakNext;
      if (session.audio) {
        session.audio.onended = speakNext;
        session.useDeviceVoice = () => {
          const start = session.index - 1;
          const remaining = splitSpeech(chunks.slice(start).join(" "), 160);
          chunks.splice(start, chunks.length - start, ...remaining);
          session.index = start;
          releaseCloudAudio(session);
          session.voiceURI = "";
          session.loading = false;
          speechStatus.textContent = "بلغ Gemini حد توليد الصوت. تُستكمل القراءة بصوت الجهاز.";
          updateSpeechControls();
          speakNext();
        };
      }
      speechStatus.textContent = "القراءة الصوتية قيد التشغيل";
      speakNext();
    }

    async function playCloudSpeech(session) {
      try {
        await session.audio.play();
        if (speechSession === session && !session.paused) {
          speechStatus.textContent = "القراءة الصوتية قيد التشغيل";
        }
      } catch (error) {
        if (speechSession !== session || error.name === "AbortError") return;
        if (error.name === "NotAllowedError") {
          session.paused = true;
          speechStatus.textContent = "الصوت جاهز. اضغط «مواصلة القراءة» لتشغيله.";
          updateSpeechControls();
        } else {
          stopSpeech();
          speechStatus.textContent = "تعذر تشغيل المقطع الصوتي.";
        }
      }
    }

    async function speechResult(text, voice, signal) {
      try {
        if (Date.now() < speechQuotaRetryAt) {
          return { quota: true, error: new Error("بلغ Gemini حد توليد الصوت. أعد المحاولة لاحقًا.") };
        }
        const response = await fetch("/chat/stream", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ operation: "speech", text, voice }),
          signal
        });
        if (!response.ok) {
          const data = await response.json().catch(() => ({}));
          const error = new Error(data.error || "تعذر توليد الصوت. جرّب مرة أخرى.");
          if (response.status === 429) {
            speechQuotaRetryAt = Date.now() + 60_000;
            return { quota: true, error };
          }
          return { error };
        }
        if (!response.headers.get("Content-Type")?.startsWith("audio/wav")) {
          throw new Error("لم يُرجع الخادم ملفًا صوتيًا.");
        }
        return { audio: await response.blob() };
      } catch (error) {
        return { error };
      }
    }

    async function loadCloudSpeech(session, text, voice, followingText) {
      session.loading = true;
      speechStatus.textContent = "جاري إعداد الصوت...";
      updateSpeechControls();
      try {
        const queued = session.prefetched || (session.index === 1 ? session.preparedFirst?.result : null);
        session.prefetched = null;
        const { audio, error, quota } = await (queued || speechResult(text, voice, session.controller.signal));
        if (speechSession !== session) return;
        if (quota && supportsDeviceSpeech) {
          session.useDeviceVoice();
          return;
        }
        if (error) throw error;
        if (session.url) URL.revokeObjectURL(session.url);
        session.url = URL.createObjectURL(audio);
        session.audio.src = session.url;
        session.audio.playbackRate = Number(speechRate.value);
        session.audio.volume = Number(speechVolume.value);
        session.loading = false;
        updateSpeechControls();
        if (followingText) {
          session.prefetched = speechResult(followingText, voice, session.controller.signal);
        }
        await playCloudSpeech(session);
      } catch (error) {
        if (speechSession !== session) return;
        stopSpeech();
        speechStatus.textContent = error.message;
      }
    }

    speechControls.hidden = false;
    let selectedVoice = "gemini:Kore";
    try { selectedVoice = localStorage.getItem(STORAGE_KEYS.SPEECH_VOICE) ?? selectedVoice; } catch (e) {}
    speechVoice.onchange = () => {
      selectedVoice = speechVoice.value;
      try { localStorage.setItem(STORAGE_KEYS.SPEECH_VOICE, selectedVoice); } catch (e) {}
      if (latestSpeechContent) prepareReplySpeech(latestSpeechContent);
    };
    function loadVoices() {
      const group = document.getElementById("deviceVoices");
      if (supportsDeviceSpeech) {
        const voices = synth.getVoices().sort((a, b) =>
          Number(/^ar/i.test(b.lang)) - Number(/^ar/i.test(a.lang)) || a.name.localeCompare(b.name));
        group.hidden = false;
        group.replaceChildren(new Option("صوت الجهاز التلقائي", ""), ...voices.map(voice =>
          new Option(voice.name + " (" + voice.lang + ")", voice.voiceURI)));
      }
      if (Array.from(speechVoice.options).some(option => option.value === selectedVoice)) {
        speechVoice.value = selectedVoice;
      }
    }
    if (supportsDeviceSpeech) synth.addEventListener("voiceschanged", loadVoices);
    loadVoices();

    speechPause.onclick = () => {
      const session = speechSession;
      if (!session || session.paused || session.loading) return;
      session.paused = true;
      if (session.audio) session.audio.pause();
      else synth.pause();
      speechStatus.textContent = "القراءة متوقفة مؤقتًا";
      updateSpeechControls();
    };
    speechResume.onclick = () => {
      const session = speechSession;
      if (!session?.paused || session.loading) return;
      session.paused = false;
      if (session.audio) {
        playCloudSpeech(session);
      } else {
        speechStatus.textContent = "القراءة الصوتية قيد التشغيل";
        synth.resume();
        if (session.nextPending) session.speakNext();
      }
      updateSpeechControls();
    };
    speechRate.addEventListener("input", () => {
      if (speechSession?.audio) speechSession.audio.playbackRate = Number(speechRate.value);
    });
    speechVolume.addEventListener("input", () => {
      if (speechSession?.audio) speechSession.audio.volume = Number(speechVolume.value);
    });
    speechReplay.onclick = () => replayLastReply?.();
    speechStop.onclick = stopSpeech;
    window.addEventListener("pagehide", clearSpeechReply);

    function loadSavedNotes() {
      try {
        const raw = localStorage.getItem(STORAGE_KEYS.NOTES);
        return raw ? JSON.parse(raw) : [];
      } catch (e) {
        return [];
      }
    }

    function saveNotesToStorage() {
      try {
        localStorage.setItem(STORAGE_KEYS.NOTES, JSON.stringify(notes));
        return true;
      } catch (e) {
        return false;
      }
    }

    function saveActiveChatToStorage(history = currentHistory) {
      try {
        if (history.length > 0) {
          localStorage.setItem(STORAGE_KEYS.ACTIVE_CHAT, JSON.stringify({
            history,
            currentNoteId: currentNoteId,
            timestamp: Date.now()
          }));
        } else {
          localStorage.removeItem(STORAGE_KEYS.ACTIVE_CHAT);
        }
      } catch (e) {}
    }

    const mobileLayout = window.matchMedia("(max-width: 768px), (pointer: coarse) and (max-height: 500px)");
    mobileLayout.addEventListener("change", closeSidebarMobile);

    function updateSidebarToggle(sidebar) {
      const expanded = mobileLayout.matches
        ? sidebar.classList.contains("open")
        : !sidebar.classList.contains("collapsed");
      document.getElementById("sidebarToggle").setAttribute("aria-expanded", String(expanded));
    }

    function handleSidebarToggle() {
      const sidebar = document.getElementById("sidebar");
      const overlay = document.getElementById("backdropOverlay");

      if (mobileLayout.matches) {
        overlay.classList.toggle("show", sidebar.classList.toggle("open"));
      } else {
        sidebar.classList.toggle("collapsed");
      }
      updateSidebarToggle(sidebar);
    }

    function closeSidebarMobile() {
      const sidebar = document.getElementById("sidebar");
      const overlay = document.getElementById("backdropOverlay");
      sidebar.classList.remove("open");
      overlay.classList.remove("show");
      updateSidebarToggle(sidebar);
    }

    function openDevModal() {
      document.getElementById("devModalOverlay").classList.add("active");
    }
    function closeDevModal() {
      document.getElementById("devModalOverlay").classList.remove("active");
    }
    function closeDevModalOnBg(e) {
      if (e.target.id === "devModalOverlay") closeDevModal();
    }

    function setStatus(text, type = "ready", iconClass = "") {
      const badge = document.getElementById("statusBadge");
      let icon = "";
      if (iconClass) {
        icon = `<i class="${iconClass}"></i> `;
      } else if (type === "streaming") {
        icon = '<i class="fa-solid fa-pen-nib fa-bounce"></i> ';
      } else if (type === "ready") {
        icon = '<i class="fa-solid fa-circle-check"></i> ';
      } else {
        icon = '<i class="fa-solid fa-bookmark"></i> ';
      }
      badge.innerHTML = icon + "<span>" + escapeHtml(text) + "</span>";
      badge.title = text;
      badge.className = "status-badge " + type;
    }

    function copyText(text, btnElement, successMsg = '<i class="fa-solid fa-check"></i> تم النسخ!') {
      const origText = btnElement.innerHTML;
      navigator.clipboard.writeText(text).then(() => {
        btnElement.innerHTML = successMsg;
        btnElement.classList.add("copied");
        setTimeout(() => {
          btnElement.innerHTML = origText;
          btnElement.classList.remove("copied");
        }, 1800);
      }).catch(() => {
        btnElement.innerHTML = successMsg;
        setTimeout(() => { btnElement.innerHTML = origText; }, 1800);
      });
    }

    function renderMarkdownToHtml(markdownText) {
      const rawHtml = marked.parse(markdownText || "");
      const sanitized = DOMPurify.sanitize(rawHtml, { ADD_ATTR: ['target', 'rel'] });
      if (!sanitized.includes("<table")) return sanitized;
      const template = document.createElement("template");
      template.innerHTML = sanitized;
      template.content.querySelectorAll("table").forEach(table => {
        const wrapper = document.createElement("div");
        wrapper.className = "message-table";
        table.replaceWith(wrapper);
        wrapper.append(table);
      });
      return template.innerHTML;
    }

    function createMessageElement(role, text = "", image = null) {
      const area = document.getElementById("chatMessagesArea");
      const wrapper = document.createElement("div");
      wrapper.className = `msg-wrapper ${role}`;

      const bubble = document.createElement("div");
      bubble.className = "msg-bubble";

      const content = document.createElement("div");
      content.className = "msg-content";

      if (role === "user") {
        content.textContent = text;
        if (image?.preview) {
          const preview = document.createElement("img");
          preview.className = "message-image";
          preview.alt = "الصورة المرفقة";
          preview.src = image.preview;
          bubble.appendChild(preview);
        }
        if (image?.name) {
          const label = document.createElement("span");
          label.className = "image-label";
          label.textContent = "صورة: " + image.name;
          bubble.appendChild(label);
        }
      } else {
        content.innerHTML = renderMarkdownToHtml(text);
      }
      bubble.appendChild(content);

      if (role === "bot") {
        const toolbar = document.createElement("div");
        toolbar.className = "msg-toolbar";

        const copyBtn = document.createElement("button");
        copyBtn.className = "msg-btn";
        copyBtn.innerHTML = '<i class="fa-regular fa-copy"></i> <span>نسخ</span>';
        copyBtn.onclick = () => copyText(wrapper.dataset.fullText || "", copyBtn);

        toolbar.appendChild(copyBtn);
        const readButton = document.createElement("button");
        readButton.type = "button";
        readButton.className = "msg-btn";
        readButton.innerHTML = '<i class="fa-solid fa-volume-high" aria-hidden="true"></i> قراءة الرد';
        readButton.setAttribute("aria-pressed", "false");
        readButton.disabled = !text;
        readButton.onclick = () => readMessage(content, readButton);
        toolbar.appendChild(readButton);
        wrapper.updateReplyActions = (available) => {
          readButton.disabled = copyBtn.disabled = !available;
        };
        wrapper.updateReplyActions(Boolean(text));
        bubble.appendChild(toolbar);
      }

      wrapper.appendChild(bubble);
      wrapper.dataset.fullText = text;
      area.appendChild(wrapper);

      if (role === "bot" && text) {
        enhanceCodeBlocks(wrapper);
      }

      scrollToBottom();
      return { wrapper, bubble, content };
    }

    function enhanceCodeBlocks(container) {
      container.querySelectorAll("pre code").forEach((codeEl) => {
        hljs.highlightElement(codeEl);

        const pre = codeEl.parentElement;
        if (pre.parentElement.classList.contains("code-container")) return;

        let langName = "code";
        codeEl.classList.forEach(cls => {
          if (cls.startsWith("language-")) {
            langName = cls.replace("language-", "");
          }
        });

        const codeContainer = document.createElement("div");
        codeContainer.className = "code-container";

        const header = document.createElement("div");
        header.className = "code-header";
        header.innerHTML = `<span>${langName.toUpperCase()}</span>`;

        const copyBtn = document.createElement("button");
        copyBtn.className = "code-copy-btn";
        copyBtn.innerHTML = '<i class="fa-regular fa-copy"></i> نسخ الكود';
        copyBtn.onclick = () => copyText(codeEl.innerText, copyBtn, '<i class="fa-solid fa-check"></i> نُسخ!');

        header.appendChild(copyBtn);
        pre.parentNode.insertBefore(codeContainer, pre);
        codeContainer.appendChild(header);
        codeContainer.appendChild(pre);
      });
    }

    function scrollToBottom() {
      const area = document.getElementById("chatMessagesArea");
      area.scrollTop = area.scrollHeight;
    }

    function renderNotesList() {
      const container = document.getElementById("notesListContainer");
      container.innerHTML = "";

      let filtered = notes;
      if (searchTerm.trim()) {
        const q = searchTerm.trim().toLowerCase();
        filtered = notes.filter(n => {
          const inTitle = n.title && n.title.toLowerCase().includes(q);
          const inChat = n.history && n.history.some(m => 
            m.parts && m.parts[0] && m.parts[0].text && m.parts[0].text.toLowerCase().includes(q)
          );
          return inTitle || inChat;
        });
      }

      filtered.sort((a, b) => {
        if (a.pinned && !b.pinned) return -1;
        if (!a.pinned && b.pinned) return 1;
        return (b.updatedAt || b.id) - (a.updatedAt || a.id);
      });

      document.getElementById("notesCountBadge").textContent = notes.length;
      document.getElementById("savedStatsText").textContent = 
        notes.length ? `${notes.length} محادثة محفوظة` : "لا توجد محادثات";

      if (filtered.length === 0) {
        container.innerHTML = `
          <div class="empty-notes">
            ${searchTerm.trim() ? '<i class="fa-solid fa-magnifying-glass" style="font-size: 20px; display:block; margin-bottom:6px; color:#94a3b8;"></i> لا توجد نتائج مطابقة' : '<i class="fa-regular fa-folder-open" style="font-size: 24px; display:block; margin-bottom:6px; color:#94a3b8;"></i> دفتر الملاحظات فارغ<br>ابدأ بمحادثة وستُحفظ هنا تلقائياً.'}
          </div>
        `;
        return;
      }

      filtered.forEach(note => {
        const card = document.createElement("div");
        card.className = `note-card ${note.id === currentNoteId ? 'active' : ''} ${note.pinned ? 'pinned' : ''}`;
        
        const count = Array.isArray(note.history) ? Math.floor(note.history.length / 2) : 0;
        const iconPrefix = note.pinned 
          ? '<i class="fa-solid fa-thumbtack" style="color: #d97706; margin-left: 5px;"></i>' 
          : '<i class="fa-regular fa-message" style="color: #64748b; margin-left: 5px;"></i>';
        
        card.innerHTML = `
          <div class="note-card-top">
            <div class="note-title" title="${escapeHtml(note.title)}">${iconPrefix}${escapeHtml(note.title)}</div>
            <div class="note-card-actions">
              <button class="note-action-btn pin-btn ${note.pinned ? 'is-pinned' : ''}" title="${note.pinned ? 'إلغاء التثبيت' : 'تثبيت'}" onclick="togglePinNote(event, ${note.id})"><i class="fa-solid fa-thumbtack"></i></button>
              <button class="note-action-btn" title="إعادة تسمية" onclick="renameNotePrompt(event, ${note.id})"><i class="fa-solid fa-pen-to-square"></i></button>
              <button class="note-action-btn" title="تصدير" onclick="exportNoteMenu(event, ${note.id})"><i class="fa-solid fa-file-export"></i></button>
              <button class="note-action-btn delete-btn" title="حذف" onclick="deleteNoteItem(event, ${note.id})"><i class="fa-regular fa-trash-can"></i></button>
            </div>
          </div>
          <div class="note-meta">
            <span><i class="fa-regular fa-clock" style="margin-left: 3px;"></i>${note.date || 'اليوم'}</span>
            <span>${count} أسئلة وأجوبة</span>
          </div>
        `;

        card.onclick = (e) => {
          if (e.target.closest(".note-card-actions")) return;
          loadNoteById(note.id);
        };

        container.appendChild(card);
      });
    }

    function escapeHtml(str) {
      if (!str) return "";
      return str.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    }

    function handleNotesSearch() {
      searchTerm = document.getElementById("notesSearchInput").value;
      renderNotesList();
    }

    function autoSaveCurrentChatToNotes() {
      if (!currentHistory || currentHistory.length === 0) return;

      const firstUserMsg = currentHistory.find(m => m.role === "user")?.parts?.[0]?.text || "محادثة جديدة";
      const cleanTitle = firstUserMsg.length > 28 ? firstUserMsg.substring(0, 28) + "..." : firstUserMsg;
      const nowStr = new Date().toLocaleTimeString("ar-EG", { hour: "2-digit", minute: "2-digit" });

      if (currentNoteId) {
        const idx = notes.findIndex(n => n.id === currentNoteId);
        if (idx !== -1) {
          notes[idx].history = JSON.parse(JSON.stringify(currentHistory));
          notes[idx].updatedAt = Date.now();
          notes[idx].date = nowStr;
        } else {
          currentNoteId = null;
        }
      }

      if (!currentNoteId) {
        const newId = Date.now();
        notes.unshift({
          id: newId,
          title: cleanTitle,
          date: nowStr,
          pinned: false,
          updatedAt: Date.now(),
          history: JSON.parse(JSON.stringify(currentHistory))
        });
        currentNoteId = newId;
      }

      const saved = saveNotesToStorage();
      saveActiveChatToStorage();
      renderNotesList();
      return saved;
    }

    function loadNoteById(id) {
      if (isGenerating) return;
      clearSpeechReply();
      clearImage();
      autoSaveCurrentChatToNotes();

      const target = notes.find(n => n.id === id);
      if (!target) return;

      currentNoteId = target.id;
      currentHistory = JSON.parse(JSON.stringify(target.history || []));
      renderCurrentHistory();
      saveActiveChatToStorage();
      renderNotesList();

      setStatus("معروضة", "ready", "fa-solid fa-book-open");
      if (mobileLayout.matches) closeSidebarMobile();
    }

    function togglePinNote(event, id) {
      event.stopPropagation();
      const n = notes.find(item => item.id === id);
      if (n) {
        n.pinned = !n.pinned;
        saveNotesToStorage();
        renderNotesList();
      }
    }

    function renameNotePrompt(event, id) {
      event.stopPropagation();
      const n = notes.find(item => item.id === id);
      if (!n) return;
      const newTitle = prompt("أدخل العنوان الجديد للمحادثة:", n.title);
      if (newTitle && newTitle.trim()) {
        n.title = newTitle.trim();
        saveNotesToStorage();
        renderNotesList();
      }
    }

    function exportNoteMenu(event, id) {
      event.stopPropagation();
      const n = notes.find(item => item.id === id);
      if (!n || !n.history) return;

      const format = prompt("اختر صيغة التصدير:\n1 = ملف Markdown (.md)\n2 = ملف نصي (.txt)\n3 = طباعة", "1");
      if (!format) return;

      let content = `# ${n.title}\nتاريخ: ${n.date}\nمساعد الذكاء الاصطناعي: Amro AI\n\n---\n\n`;
      n.history.forEach(m => {
        const sender = m.role === "user" ? "أنت" : "Amro AI";
        const text = m.parts?.[0]?.text || "";
        content += `### ${sender}:\n${text}\n\n`;
      });

      if (format === "1") {
        downloadFile(`${n.title}.md`, content, "text/markdown");
      } else if (format === "2") {
        downloadFile(`${n.title}.txt`, content, "text/plain");
      } else if (format === "3") {
        window.print();
      }
    }

    function downloadFile(filename, text, type) {
      const blob = new Blob([text], { type: `${type};charset=utf-8` });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    }

    function deleteNoteItem(event, id) {
      event.stopPropagation();
      if (!confirm("هل تريد حذف هذه المحادثة من دفتر الملاحظات؟")) return;

      notes = notes.filter(n => n.id !== id);
      saveNotesToStorage();

      if (currentNoteId === id) {
        clearSpeechReply();
        currentNoteId = null;
        currentHistory = [];
        saveActiveChatToStorage();
        showWelcomeMessage();
      }
      renderNotesList();
    }

    function confirmClearAllNotes() {
      if (notes.length === 0) return;
      if (confirm("⚠️ هل أنت متأكد من مسح كافة المحادثات المحفوظة؟")) {
        clearSpeechReply();
        notes = [];
        currentNoteId = null;
        currentHistory = [];
        saveNotesToStorage();
        saveActiveChatToStorage();
        showWelcomeMessage();
        renderNotesList();
      }
    }

    function createNewChat() {
      if (isGenerating) return;
      clearSpeechReply();
      clearImage();
      autoSaveCurrentChatToNotes();

      currentHistory = [];
      currentNoteId = null;
      saveActiveChatToStorage();
      showWelcomeMessage();
      renderNotesList();
      setStatus("جاهز ✨", "ready");

      if (mobileLayout.matches) closeSidebarMobile();
      document.getElementById("questionInput").focus();
    }

    function renderCurrentHistory() {
      const area = document.getElementById("chatMessagesArea");
      area.innerHTML = "";

      if (!currentHistory || currentHistory.length === 0) {
        showWelcomeMessage();
        return;
      }

      currentHistory.forEach(msg => {
        const text = msg.parts?.[0]?.text || "";
        if (text) {
          createMessageElement(msg.role === "user" ? "user" : "bot", text, msg.image);
        }
      });
      scrollToBottom();
    }

    function showWelcomeMessage(firstVisit = false, returning = false) {
      const area = document.getElementById("chatMessagesArea");
      if (!firstVisit) {
        const hint = document.createElement("p");
        hint.className = "welcome-back";
        hint.textContent = returning ? "أهلًا بعودتك! ابدأ محادثة جديدة." : "اكتب رسالة أو أرفق صورة للبدء.";
        area.replaceChildren(hint);
        return;
      }
      area.innerHTML = `
        <div class="welcome-card">
          <h3><i class="fa-solid fa-wand-magic-sparkles" style="color: #2563eb;"></i> <span>أهلاً بك في Amro AI CHAT</span></h3>
          <p>أنا مساعدك الذكي المطور بواسطة المهندس <strong>عمرو الشرافي</strong>. جاهز للإجابة عن أسئلتك، كتابة الأكواد والحلول التقنية، وتنسيق الأفكار بكل سرعة ودقة.</p>
          <div class="welcome-hint"><i class="fa-regular fa-comment-dots" style="color: #2563eb; margin-left: 4px;"></i> تفضل بكتابة استفسارك في الأسفل للبدء مباشرة.</div>
        </div>
      `;
    }

    function handleSendMessage() {
      if (isGenerating || imageRead) return;

      const input = document.getElementById("questionInput");
      const image = attachedImage;
      const question = input.value.trim() || (image ? "صف هذه الصورة واشرح ما يظهر فيها." : "");
      if (!question) return;

      const userMessage = { role: "user", parts: [{ text: question }] };
      if (image) userMessage.image = { name: image.name };
      input.value = "";
      adjustTextareaHeight(input);
      clearImage();
      startMessageTurn(userMessage, image);
    }

    function startMessageTurn(userMessage, image) {
      createMessageElement("user", userMessage.parts[0].text, image);
      sendMessageTurn({ userMessage, image, bot: createMessageElement("bot", "") });
    }

    async function sendMessageTurn(turn) {
      const { userMessage, image, bot: botElements } = turn;
      const question = userMessage.parts[0].text;
      const existingPartial = turn.partialReply;
      const replacesPartial = Boolean(existingPartial && currentHistory.at(-1) === existingPartial);
      const requestHistory = replacesPartial ? currentHistory.slice(0, -2) : currentHistory.slice();
      const input = document.getElementById("questionInput");

      setGeneratingUI(true);
      setStatus("يكتب الآن...", "streaming", "fa-solid fa-pen-nib fa-bounce");

      if (speechSession?.button?.closest(".msg-wrapper") === botElements.wrapper) clearSpeechReply();
      botElements.wrapper.dataset.fullText = "";
      botElements.wrapper.updateReplyActions(false);
      botElements.content.innerHTML = `
        <div class="typing-box">
          <i class="fa-solid fa-pen-nib fa-bounce" style="color: #1d4ed8;"></i>
          <span>جاري التفكير والكتابة...</span>
          <span class="typing-dots"><span></span><span></span><span></span></span>
          <span class="streaming-cursor"></span>
        </div>
      `;

      abortController = new AbortController();
      const signal = abortController.signal;
      let fullAnswer = "";
      let speechPreparationStarted = false;
      const saveInterruptedChat = () => {
        const history = [...requestHistory, userMessage];
        const text = fullAnswer || existingPartial?.parts[0].text;
        if (text) history.push({ role: "model", parts: [{ text }] });
        saveActiveChatToStorage(history);
      };
      window.addEventListener("pagehide", saveInterruptedChat);

      try {
        const response = await fetch("/chat/stream", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            question: question,
            history: requestHistory.slice(-20).map(message => ({
              role: message.role,
              parts: [{ text: (message.parts?.[0]?.text || "").slice(0, 4000) }]
            })),
            image: image ? { mime_type: image.mime_type, data: image.data } : undefined
          }),
          signal
        });

        if (response.status === 429) {
          const errData = await response.json();
          throw new Error(errData.error || "تم تجاوز حد الطلبات المؤقت (Rate Limit)، يرجى الانتظار قليلاً.");
        }

        if (!response.ok) {
          const errData = await response.json().catch(() => ({}));
          throw new Error(errData.error || `خطأ في الاتصال (${response.status})`);
        }

        const reader = response.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";
        let completed = false;

        while (true) {
          const { done, value } = await reader.read();
          if (done) break;

          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop();

          for (const line of lines) {
            const trimmed = line.trim();
            if (!trimmed.startsWith("data: ")) continue;
            const dataStr = trimmed.slice(6).trim();

            if (dataStr === "[DONE]") {
              completed = true;
              break;
            }

            const parsed = JSON.parse(dataStr);
            if (parsed.error) throw new Error(parsed.error);
            if (parsed.chunk) {
              fullAnswer += parsed.chunk;
              botElements.content.innerHTML = renderMarkdownToHtml(fullAnswer) + ' <span class="streaming-cursor"></span>';
              if (!speechPreparationStarted && speechVoice.value.startsWith("gemini:") &&
                  fullAnswer.length >= 220 && speechText(botElements.content).length >= 220) {
                prepareReplySpeech(botElements.content);
                speechPreparationStarted = true;
              }
              scrollToBottom();
            }
          }
        }

        signal.throwIfAborted();
        if (!completed || !fullAnswer) throw new Error("لم يكتمل رد النموذج. جرّب الإرسال مجددًا.");
        botElements.content.innerHTML = renderMarkdownToHtml(fullAnswer);
        botElements.wrapper.dataset.fullText = fullAnswer;
        botElements.wrapper.updateReplyActions(true);
        enhanceCodeBlocks(botElements.wrapper);
        prepareReplySpeech(botElements.content);

        currentHistory = [...requestHistory, userMessage, { role: "model", parts: [{ text: fullAnswer }] }];
        turn.partialReply = null;

        autoSaveCurrentChatToNotes();
        setStatus(currentNoteId ? "محفوظة" : "جاهز", "ready");

      } catch (err) {
        const stopped = err.name === "AbortError";
        const partialText = fullAnswer || existingPartial?.parts[0].text;
        if (partialText) {
          const reason = stopped ? "تم إيقاف الرد" : "انقطع الرد قبل اكتماله";
          botElements.content.innerHTML = renderMarkdownToHtml(partialText);
          const notice = document.createElement("div");
          notice.className = "response-notice image-label";
          notice.textContent = reason;
          botElements.content.appendChild(notice);
          botElements.wrapper.dataset.fullText = partialText;
          botElements.wrapper.updateReplyActions(true);
          enhanceCodeBlocks(botElements.wrapper);
          turn.partialReply = { role: "model", parts: [{ text: partialText }] };
          currentHistory = [...requestHistory, userMessage, turn.partialReply];
          autoSaveCurrentChatToNotes();
          setStatus(reason, "ready", "fa-solid fa-circle-stop");
        } else if (stopped) {
          botElements.content.textContent = "تم إيقاف توليد الإجابة.";
          setStatus("متوقف", "ready", "fa-solid fa-circle-stop");
        } else {
          botElements.content.innerHTML = `<span style="color: #dc2626; font-weight: 700;"><i class="fa-solid fa-triangle-exclamation"></i> عذراً: ${escapeHtml(err.message)}</span>`;
          setStatus("خطأ", "ready", "fa-solid fa-triangle-exclamation");
        }

        const retry = document.createElement("button");
        retry.type = "button";
        retry.className = "msg-btn response-notice retry-message";
        retry.textContent = "إعادة الإرسال";
        retry.onclick = () => {
          if (isGenerating) return;
          retry.remove();
          if (botElements.wrapper.parentElement?.lastElementChild === botElements.wrapper) {
            sendMessageTurn(turn);
          } else {
            startMessageTurn(userMessage, image);
          }
        };
        botElements.content.appendChild(retry);
      } finally {
        window.removeEventListener("pagehide", saveInterruptedChat);
        abortController = null;
        setGeneratingUI(false);
        input.focus();
        scrollToBottom();
      }
    }

    function handleStopGeneration() {
      if (abortController) {
        abortController.abort();
        abortController = null;
      }
    }

    function setGeneratingUI(active) {
      isGenerating = active;
      attachImage.disabled = active;
      document.getElementById("sendBtn").style.display = active ? "none" : "flex";
      document.getElementById("stopBtn").style.display = active ? "flex" : "none";
    }

    const textarea = document.getElementById("questionInput");
    function adjustTextareaHeight(el) {
      el.style.height = "auto";
      el.style.height = el.scrollHeight + "px";
    }
    textarea.addEventListener("input", function() { adjustTextareaHeight(this); });

    function fitKeyboardViewport() {
      const viewport = window.visualViewport;
      const root = document.documentElement;
      if (viewport && mobileLayout.matches && document.activeElement === textarea && viewport.scale === 1) {
        root.style.setProperty("--keyboard-viewport-height", viewport.height + "px");
      } else {
        root.style.removeProperty("--keyboard-viewport-height");
      }
    }

    window.visualViewport?.addEventListener("resize", fitKeyboardViewport);
    textarea.addEventListener("focus", fitKeyboardViewport);
    textarea.addEventListener("blur", fitKeyboardViewport);
    mobileLayout.addEventListener("change", fitKeyboardViewport);

    textarea.addEventListener("keydown", function(e) {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !mobileLayout.matches) {
        e.preventDefault();
        handleSendMessage();
      }
    });

    function archiveLastChat() {
      let saved;
      try {
        saved = JSON.parse(localStorage.getItem(STORAGE_KEYS.ACTIVE_CHAT));
      } catch (e) {
        return;
      }
      if (!Array.isArray(saved?.history) || !saved.history.length) return;

      const existing = notes.find(note => note.id === saved.currentNoteId);
      let archived = Boolean(existing && (
        existing.updatedAt > saved.timestamp ||
        JSON.stringify(existing.history) === JSON.stringify(saved.history)
      ));
      if (!archived) {
        currentHistory = saved.history;
        currentNoteId = existing?.id ?? null;
        archived = autoSaveCurrentChatToNotes();
      }
      currentHistory = [];
      currentNoteId = null;
      if (archived) saveActiveChatToStorage();
      return archived;
    }

    function initApplication() {
      const archived = archiveLastChat();
      renderNotesList();
      let firstVisit = true;
      try {
        firstVisit = localStorage.getItem(STORAGE_KEYS.WELCOMED) !== "1";
        localStorage.setItem(STORAGE_KEYS.WELCOMED, "1");
      } catch (e) {}
      showWelcomeMessage(firstVisit, !firstVisit);
      if (archived === false) setStatus("تعذر حفظ المحادثة السابقة في المتصفح", "ready", "fa-solid fa-triangle-exclamation");
    }

    window.addEventListener("DOMContentLoaded", initApplication);
  </script>
</body>
</html>
"""

# ==========================================
# 5. مسارات الـ Backend
# ==========================================

@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    return response

@app.route("/")
@app.route("/api")
@app.route("/api/index")
@app.route("/api/index.py")
def home():
    return render_template_string(HTML_TEMPLATE)

@app.route("/chat/stream", methods=["GET", "POST"])
@app.route("/api/chat/stream", methods=["GET", "POST"])
def chat_stream():
    if request.method == "GET":
        return jsonify({"status": "active", "endpoint": "chat_stream"})

    data = request.get_json(silent=True)
    if isinstance(data, dict) and data.get("operation") == "speech":
        return generate_speech()

    client_ip = get_client_ip()
    allowed, retry_after = rate_limiter.is_allowed(client_ip)
    if not allowed:
        return jsonify({
            "error": f"تم تجاوز الحد المسموح للطلبات المؤقتة (Rate Limit). يرجى الانتظار {retry_after} ثانية."
        }), 429, {"Retry-After": str(retry_after)}

    api_key = get_api_key()
    if not api_key:
        return jsonify({
            "error": "مفتاح Gemini API غير مضبوط في ملف .env."
        }), 500

    contents, err_msg = validate_and_sanitize_payload(data)
    if err_msg:
        return jsonify({"error": err_msg}), 400

    payload = {
        "system_instruction": {
            "parts": [{"text": SYSTEM_INSTRUCTION_TEXT}]
        },
        "contents": contents,
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": 4096
        }
    }

    def generate_events():
        upstream_statuses = set()
        blocked = False
        stream_success = False

        for model in PRIMARY_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"
            headers = {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json"
            }

            try:
                with requests.post(url, headers=headers, json=payload, stream=True, timeout=(8, 25)) as res:
                    if not res.ok:
                        upstream_statuses.add(res.status_code)
                        app.logger.warning("Gemini stream rejected: model=%s status=%s", model, res.status_code)
                        continue

                    for line in res.iter_lines():
                        if not line:
                            continue
                        line_str = line.decode("utf-8")
                        if line_str.startswith("data: "):
                            data_content = line_str[6:].strip()
                            try:
                                parsed_data = json.loads(data_content)
                                if parsed_data.get("promptFeedback", {}).get("blockReason"):
                                    blocked = True
                                candidates = parsed_data.get("candidates", [])
                                if candidates:
                                    parts = candidates[0].get("content", {}).get("parts", [])
                                    for p in parts:
                                        text_chunk = p.get("text", "")
                                        if text_chunk:
                                            stream_success = True
                                            event_data = json.dumps({"chunk": text_chunk, "model": model}, ensure_ascii=False)
                                            yield f"data: {event_data}\n\n"
                            except Exception:
                                continue

                    if stream_success:
                        yield "data: [DONE]\n\n"
                        return

            except requests.RequestException as error:
                app.logger.warning("Gemini stream failed: model=%s type=%s", model, type(error).__name__)
                if stream_success:
                    yield 'data: {"error":"انقطع الاتصال بالنموذج قبل اكتمال الرد."}\n\n'
                    return

        if blocked:
            error_msg = "أوقف Gemini هذا الطلب. جرّب صياغة سؤال مختلف أو اختيار صورة أخرى."
        elif 429 in upstream_statuses:
            error_msg = "بلغ Gemini حد الاستخدام مؤقتًا. جرّب مرة أخرى بعد قليل."
        elif upstream_statuses and upstream_statuses <= {400, 404, 415, 422} and len(contents[-1]["parts"]) > 1:
            error_msg = "رفض Gemini طلب الصورة. جرّب إعادة حفظها بصيغة JPEG أو PNG وإرفاقها مجددًا."
        else:
            error_msg = "تعذر الاتصال بنموذج متاح من Gemini حاليًا. جرّب الإرسال مجددًا بعد قليل."
        yield f"data: {json.dumps({'error': error_msg}, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return Response(
        stream_with_context(generate_events()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no"
        }
    )

@app.route("/chat", methods=["GET", "POST"])
@app.route("/api/chat", methods=["GET", "POST"])
def chat_legacy():
    if request.method == "GET":
        return jsonify({"status": "active", "endpoint": "chat"})

    client_ip = get_client_ip()
    allowed, retry_after = rate_limiter.is_allowed(client_ip)
    if not allowed:
        return jsonify({
            "error": f"تم تجاوز الحد المسموح للطلبات المؤقتة. يرجى الانتظار {retry_after} ثانية."
        }), 429, {"Retry-After": str(retry_after)}

    api_key = get_api_key()
    if not api_key:
        return jsonify({"error": "مفتاح Gemini API غير مهيأ."}), 500

    contents, err_msg = validate_and_sanitize_payload(request.get_json(silent=True))
    if err_msg:
        return jsonify({"error": err_msg}), 400

    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_INSTRUCTION_TEXT}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": 4096}
    }

    errors = []
    for model in PRIMARY_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            res = requests.post(
                url,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=payload,
                timeout=10
            )
            if res.ok:
                parts = res.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
                answer = "\n".join(p["text"] for p in parts if "text" in p).strip()
                if answer:
                    return jsonify({"answer": answer, "model": model, "status": "success"})
            err_msg = res.json().get("error", {}).get("message", res.text[:200])
            errors.append(f"{model}: {err_msg}")
        except Exception as e:
            errors.append(f"{model}: {str(e)}")

    return jsonify({"error": "تعذر توليد الإجابة من النماذج.", "details": errors}), 503

@app.post("/speech")
@app.post("/api/speech")
def generate_speech():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "بيانات القراءة غير صالحة."}), 400
    text = data.get("text")
    voice = data.get("voice")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_SPEECH_CHARS:
        return jsonify({"error": "نص القراءة فارغ أو يتجاوز الحد المسموح."}), 400
    if not isinstance(voice, str) or voice not in SPEECH_VOICES:
        return jsonify({"error": "اختر صوتًا متاحًا من القائمة."}), 400

    allowed, retry_after = rate_limiter.is_allowed(get_client_ip())
    if not allowed:
        return jsonify({"error": "بلغت حد الطلبات المؤقت. أعد المحاولة بعد قليل."}), 429, {
            "Retry-After": str(retry_after)
        }
    api_key = get_api_key()
    if not api_key:
        return jsonify({"error": "مفتاح Gemini غير متاح. يمكنك اختيار صوت الجهاز."}), 503

    payload = {
        "model": SPEECH_MODEL,
        "input": [{
            "type": "user_input",
            "content": [{
                "type": "text",
                "text": text.strip(),
                "annotations": [{
                    "type": "speech_metadata",
                    "style": (
                        "Read verbatim with clear articulation and natural conversational pacing. "
                        "For Arabic, use Modern Standard Arabic with accurate vowels and natural pauses. "
                        "Pronounce foreign words in their original language where possible."
                    ),
                }],
            }],
        }],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}]},
    }
    try:
        with requests.post(
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            headers={"x-goog-api-key": api_key},
            json=payload,
            timeout=(5, 45),
        ) as result:
            if result.status_code == 429:
                return jsonify({"error": "بلغ Gemini حد توليد الصوت. جرّب صوت الجهاز أو أعد المحاولة لاحقًا."}), 429
            result.raise_for_status()
            output = result.json()

        for step in output.get("steps", []):
            if step.get("type") != "model_output":
                continue
            for part in step.get("content", []):
                if part.get("type") != "audio" or part.get("mime_type") != "audio/wav":
                    continue
                encoded = part.get("data", "")
                if len(encoded) > ((MAX_SPEECH_BYTES + 2) // 3) * 4:
                    break
                audio = base64.b64decode(encoded, validate=True)
                if len(audio) <= MAX_SPEECH_BYTES and audio.startswith(b"RIFF") and audio[8:12] == b"WAVE":
                    return Response(audio, mimetype="audio/wav", headers={"Cache-Control": "no-store"})
    except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
        app.logger.warning("Gemini speech failed: %s", type(error).__name__)

    return jsonify({"error": "تعذر توليد الصوت من Gemini. أعد المحاولة أو اختر صوت الجهاز."}), 502


@app.route("/<path:subpath>", methods=["GET", "POST"])
def catch_all(subpath):
    subpath_clean = subpath.strip("/").lower()
    if request.method == "POST":
        if "stream" in subpath_clean:
            return chat_stream()
        return chat_legacy() if "chat" in subpath_clean else chat_stream()

    if "chat/stream" in subpath_clean:
        return jsonify({"status": "active", "endpoint": "chat_stream"})
    if "chat" in subpath_clean:
        return jsonify({"status": "active", "endpoint": "chat"})
    return render_template_string(HTML_TEMPLATE)

@app.errorhandler(413)
def handle_request_too_large(error):
    return jsonify({"error": "حجم الطلب كبير جداً. جرّب صورة أصغر."}), 413


@app.errorhandler(404)
def handle_404(e):
    if request.method == "POST":
        return chat_stream()
    return render_template_string(HTML_TEMPLATE), 200

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 7860))
    print(f"🚀 Amro AI CHAT يعمل الآن بنجاح على المنفذ: {port}")
    app.run(host="0.0.0.0", port=port, debug=False)
