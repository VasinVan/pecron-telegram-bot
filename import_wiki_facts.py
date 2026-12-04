"""Build the offline CC BY-SA fact collection from Wikipedia's Russian archive."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import re
import tempfile
from urllib.parse import quote
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup


ARCHIVE = "https://ru.wikipedia.org/wiki/" + quote("Проект:Знаете_ли_вы/Архив_рубрики/")
USER_AGENT = "PecronTelegramBot/1.0 (Russian Did You Know archive import)"
PICTURE = re.compile(r"\s*\(\s*(?:см\.\s*)?(?:на\s+)?(?:илл\.|фото|рис\.)(?:\s*[^)]*)?\)", re.I)
UNSUITABLE = re.compile(
    r"\b(?:погиб\w*|убий\w*|убил\w*|казн\w*|расстрел\w*|геноцид\w*|жертв\w*|"
    r"самоубий\w*|теракт\w*|изнасил\w*|порногр\w*|пытк\w*|политик\w*|"
    r"президент\w*|губернатор\w*|выбор\w*|премьер-министр\w*|в настоящее время|"
    r"в этом году|на сегодняшний день|на илл\.|на фото|сегодня|военн\w*|"
    r"войн\w*|войск\w*|бомбард\w*|нацис\w*|фашис\w*|гетто|концлаг\w*|"
    r"аборт\w*|фетиш\w*|секс\w*|оскорбл\w*|зондеркоманд\w*|раб(?:а|ов|ы|ство)\w*|"
    r"катастроф\w*|осудил\w*|осуждён\w*|осужден\w*|шпионаж\w*|санкци\w*|"
    r"до сих пор|в прошлом году|в наши дни)\b", re.I
)
VAGUE_START = re.compile(
    r"^(?:это[тй]?|эта|эти|он[аи]?|его|её|они|такой|такая|один из|одна из|"
    r"однажды|в одном из|в одной из|благодаря этому)\b", re.I
)


def fetch_month(args):
    month, cache = args
    target = cache / f"{month}.html"
    if not target.exists():
        request = Request(ARCHIVE + month, headers={"User-Agent": USER_AGENT})
        with urlopen(request, timeout=25) as response:
            target.write_bytes(response.read())
    return month, target.read_bytes()


def entries(month, html):
    soup = BeautifulSoup(html, "html.parser")
    for section in soup.select(".mw-parser-output section"):
        header = section.find("h2")
        if not header or not re.match(r"\d", header.get("id", "")):
            continue
        if month.endswith("-04") and re.match(r"^(?:[1-4]|3[01])\D", header["id"]):
            continue
        url = ARCHIVE + month + "#" + quote(header["id"])
        for listing in section.find_all("ul", recursive=False):
            for item in listing.find_all("li", recursive=False):
                if not item.find("a"):
                    continue
                for note in item.select("sup, .reference, .noprint"):
                    note.decompose()
                text = " ".join(PICTURE.sub("", item.get_text()).split()).lstrip("…. ")
                text = re.sub(r"\s+([,.])", r"\1", text)
                if not 38 <= len(text) <= 135 or not re.search(r'[\w).»”"]$', text):
                    continue
                if not text.endswith("."):
                    text += "."
                text = text[0].upper() + text[1:]
                if (UNSUITABLE.search(text) or VAGUE_START.search(text)
                        or any(mark in text for mark in ("…", "?", "!", ";", "http", "[", "]"))
                        or re.search(r"\.\s+[А-ЯЁA-Z]", text[:-1])):
                    continue
                # The archive also contains teasers that hide the main subject
                # behind a link. Require a recognisable part of its article title.
                words = {word[:4] for word in re.findall(r"[^\W\d_]{4,}", text.casefold())}
                titles = " ".join(link.get("title", "") for link in item.select("b a[title]"))
                if not words.intersection(word[:4] for word in re.findall(r"[^\W\d_]{4,}", titles.casefold())):
                    continue
                yield text, url


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=2000)
    parser.add_argument("--first-year", type=int, default=2019)
    parser.add_argument("--last-year", type=int, default=2025)
    parser.add_argument("--cached-only", action="store_true")
    options = parser.parse_args()
    cache = Path(tempfile.gettempdir()) / "aes-por-wikipedia-cache"
    cache.mkdir(exist_ok=True)
    months = [(f"{year}-{month:02d}", cache)
              for year in range(options.last_year, options.first_year-1, -1) for month in range(1, 13)]
    candidates = {}
    with ThreadPoolExecutor(4) as pool:
        jobs = {month: pool.submit(fetch_month, (month, path)) for month, path in months
                if not options.cached_only or (path / f"{month}.html").exists()}
        for month, job in jobs.items():
            try:
                page, html = job.result()
            except OSError as error:
                print(f"{month}: {error}")
                continue
            for text, url in entries(page, html):
                normalized = re.sub(r"\W+", "", text.casefold().replace("ё", "е"))
                candidates.setdefault(normalized, (text, url))
    if len(candidates) < options.count:
        parser.exit(1, f"Only {len(candidates)} short unique facts passed the filters.\n")
    randomizer = random.Random(273)
    selected = randomizer.sample(list(candidates.values()), options.count)
    catalog = {"source": ARCHIVE, "license": "https://creativecommons.org/licenses/by-sa/4.0/",
               "adaptation": "Текст отобран и отформатирован для Telegram.",
               "facts": selected}
    path = Path(__file__).with_name("wiki_facts.json")
    path.write_text(json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))+"\n", encoding="utf-8")
    print(f"{len(selected)} facts from {len(candidates)} candidates written to {path.name}.")


if __name__ == "__main__":
    main()
