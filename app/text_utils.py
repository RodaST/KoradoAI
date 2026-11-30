"""Text normalization utilities shared across ingestion and retrieval.

Extraction LLMs (Haiku) occasionally emit Serbian Cyrillic characters for
Croatian content. To keep the downstream corpus in a single alphabet we
transliterate at every write boundary (knowledge_facts, qa_pairs, entities)
and at every LLM output boundary (answers, streamed chunks).
"""
from __future__ import annotations


_CYR_PAIRS = [
    ("љ","lj"),("Љ","Lj"),("њ","nj"),("Њ","Nj"),("џ","dž"),("Џ","Dž"),
    ("а","a"),("б","b"),("в","v"),("г","g"),("д","d"),("ђ","đ"),("е","e"),
    ("ж","ž"),("з","z"),("и","i"),("ј","j"),("к","k"),("л","l"),("м","m"),
    ("н","n"),("о","o"),("п","p"),("р","r"),("с","s"),("т","t"),("ћ","ć"),
    ("у","u"),("ф","f"),("х","h"),("ц","c"),("ч","č"),("ш","š"),
    ("А","A"),("Б","B"),("В","V"),("Г","G"),("Д","D"),("Ђ","Đ"),("Е","E"),
    ("Ж","Ž"),("З","Z"),("И","I"),("Ј","J"),("К","K"),("Л","L"),("М","M"),
    ("Н","N"),("О","O"),("П","P"),("Р","R"),("С","S"),("Т","T"),("Ћ","Ć"),
    ("У","U"),("Ф","F"),("Х","H"),("Ц","C"),("Ч","Č"),("Ш","Š"),
    # Russian-only letters LLMs sometimes emit for Croatian text
    ("ё","jo"),("й","j"),("щ","šč"),("ъ",""),("ы","y"),("ь",""),
    ("э","e"),("ю","ju"),("я","ja"),
    ("Ё","Jo"),("Й","J"),("Щ","Šč"),("Ъ",""),("Ы","Y"),("Ь",""),
    ("Э","E"),("Ю","Ju"),("Я","Ja"),
]


def to_latin(text: str | None) -> str:
    """Transliterate any Serbian Cyrillic in text to Latin. Safe on None/empty."""
    if not text:
        return text or ""
    for src, dst in _CYR_PAIRS:
        text = text.replace(src, dst)
    return text
