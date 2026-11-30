from datetime import date

import pytest

from app.periods import parse_period

TODAY = date(2026, 11, 19)


@pytest.mark.parametrize("q, expected", [
    ("Što si govorio o umjetnoj inteligenciji ove jeseni?", (date(2026, 9, 1), date(2026, 11, 19))),
    ("sta si rekao prosle jeseni o raketama", (date(2025, 9, 1), date(2025, 11, 30))),
    ("o čemu ste pričali ovog ljeta", (date(2026, 6, 1), date(2026, 8, 31))),
    ("što si rekao zimi 2025", (date(2024, 12, 1), date(2025, 2, 28))),
    ("Što je Korado rekao u ožujku 2025?", (date(2025, 3, 1), date(2025, 3, 31))),
    ("sto si pricao u listopadu", (date(2026, 10, 1), date(2026, 10, 31))),
    ("sto si pricao u prosincu", (date(2025, 12, 1), date(2025, 12, 31))),
    ("što si govorio prošle godine o Kini", (date(2025, 1, 1), date(2025, 12, 31))),
    ("što si govorio ove godine", (date(2026, 1, 1), TODAY)),
    ("kako se tvoj stav mijenjao u 2024. godini", (date(2024, 1, 1), date(2024, 12, 31))),
    ("o čemu si nedavno govorio", (date(2026, 8, 21), TODAY)),
    ("prošli mjesec si spominjao Starship", (date(2026, 10, 1), date(2026, 10, 31))),
    ("Kako se mijenjao tvoj stav o AI od 2023. do danas?", (date(2023, 1, 1), TODAY)),
    ("što si govorio od 2022. do 2024. o Kini", (date(2022, 1, 1), date(2024, 12, 31))),
])
def test_ranges(q, expected):
    p = parse_period(q, TODAY)
    assert p is not None, q
    assert (p[0], p[1]) == expected


def test_latest():
    assert parse_period("Sažmi zadnju emisiju", TODAY)[0] == "latest"
    assert parse_period("o čemu je bila najnovija epizoda", TODAY)[0] == "latest"


@pytest.mark.parametrize("q", [
    "kako odgajati djecu",
    "Sažmi emisiju 17.11.2026.",
    "Što misliš o kriptovalutama?",
    "koliko košta 2000 eura",          # not a year in range
    "što misliš o letu na Mars 2030",   # future year
])
def test_no_period(q):
    assert parse_period(q, TODAY) is None
