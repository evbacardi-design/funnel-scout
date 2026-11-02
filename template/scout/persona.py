"""Личность агента в конкретной разведке.

Контакты берутся из .env, а ответы на вопросы-развилки («кто вы», «готовы купить?»)
выбираются случайно — и записываются, чтобы было видно, по какой ветке шла воронка.
"""
import random
from datetime import datetime

from .config import PERSONA_EMAIL, PERSONA_NAME, PERSONA_PHONE
from .investigation import Investigation


def fresh(email: str) -> str:
    """Новый адрес для школы, а письма — в тот же ящик: ящик+метка@gmail.com (Gmail игнорирует «+…»).
    Нужен, когда школа уже знает агента и продолжает воронку с середины (школа-P: «Вы уже подписаны»)."""
    local, _, domain = email.partition("@")
    tag = "".join(random.choices("abcdefghijkmnpqrstuvwxyz23456789", k=6))
    return f"{local.split('+')[0]}+{tag}@{domain}"


class Persona:
    def __init__(self, inv: Investigation, data: dict):
        self.inv = inv
        self.data = data

    @classmethod
    def load(cls, inv: Investigation, telegram: str = "", fresh_email: bool = False) -> "Persona":
        p = inv.path / "persona.json"
        if p.exists():
            import json
            return cls(inv, json.loads(p.read_text(encoding="utf-8")))
        persona = cls(inv, {
            "name": PERSONA_NAME,
            "email": fresh(PERSONA_EMAIL) if fresh_email else PERSONA_EMAIL,
            "phone": PERSONA_PHONE,
            "telegram": telegram,
            "choices": [],
        })
        persona.save()
        return persona

    @property
    def first_name(self) -> str:
        return (self.data["name"].split() or [""])[0]

    def pick(self, where: str, question: str, options: list[str]) -> str:
        answer = random.choice(options)
        self.data["choices"].append({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "where": where,
            "question": question.strip()[:300],
            "options": options,
            "answer": answer,
        })
        self.save()
        return answer

    def save(self):
        self.inv.write_json("persona.json", self.data)
