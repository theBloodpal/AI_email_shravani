import os
import requests
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("OPENROUTER_API_KEY")
MODEL = os.getenv("MODEL_NAME", "openai/gpt-4o-mini")


def _chat_completion(messages: list[dict], temperature: float = 0.3) -> str | None:
    if not API_KEY:
        return None
    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "http://localhost",
        "X-Title": "AI Email Automation Agent",
    }
    payload = {"model": MODEL, "messages": messages, "temperature": temperature}
    try:
        res = requests.post(url, headers=headers, json=payload, timeout=45)
        if res.status_code == 200:
            return res.json()["choices"][0]["message"]["content"]
    except Exception:
        return None
    return None

def enhance_email(text: str):
    try:
        if not API_KEY:
            return text
        reply = _chat_completion(
            [
                {
                    "role": "system",
                    "content": (
                        "You are an expert email copywriter. "
                        "Rewrite the email to be more professional, engaging, and persuasive. "
                        "Keep it concise and clear. Preserve placeholders like {first_name}. "
                        "Do not add a subject line."
                    ),
                },
                {"role": "user", "content": text},
            ],
            temperature=0.7,
        )
        return reply if reply else text

    except Exception as e:
        print("ERROR:", str(e))
        return text


def answer_email_question(
    question: str,
    email_context: str,
    grounded_note: str = "",
    history: list[dict[str, str]] | None = None,
) -> str:
    fallback = (
        "I couldn't generate an LLM answer right now. "
        "Please verify OPENROUTER_API_KEY and try again."
    )
    memory = history or []
    messages: list[dict] = [
            {
                "role": "system",
                "content": (
                    "You are an email analytics assistant. "
                    "Answer the user's question using only the provided email context. "
                    "If information is missing, clearly say so. "
                    "Be accurate, concise, and include bullet points when useful. "
                    "Always include a one-line grounding statement at the top."
                ),
            },
        ]
    for turn in memory[-8:]:
        role = (turn.get("role") or "").strip().lower()
        content = (turn.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            messages.append({"role": role, "content": content})
    messages.append(
            {
                "role": "user",
                "content": (
                    f"Question:\n{question}\n\n"
                    f"Grounding note:\n{grounded_note}\n\n"
                    f"Email context:\n{email_context}\n\n"
                    "Return a factual answer grounded in this context."
                ),
            },
        )
    reply = _chat_completion(
        messages,
        temperature=0.2,
    )
    return reply if reply else fallback
if __name__ == "__main__":
    enhance_email("hello")