"""Learner's books offered in the scheme builder, by class and subject.

Source: KICD List of Approved Learning Materials, PP1-Grade 9 (December 2024),
copy at educationnews.co.ke. Grade 9 subjects after Kiswahili come from the
list as reproduced by teachersupdates.news. Teacher's guides are left out.
Format: "subject: title|title". "*" stands for the subject's usual name.
"""
import re

_NAMES = {"english": "English", "math": "Mathematics", "science": "Science and Technology",
          "integrated": "Integrated Science", "social": "Social Studies", "cre": "Christian Religious Education",
          "ire": "Islamic Religious Education", "agriculture": "Agriculture", "environmental": "Environmental Activities",
          "creative": "Creative Activities", "arts": "Creative Arts", "pretech": "Pre-Technical Studies",
          "homescience": "Home Science", "phe": "Physical and Health Education", "music": "Music",
          "artcraft": "Art and Craft", "french": "French", "arabic": "Arabic", "lifeskills": "Life Skills",
          "business": "Business Studies", "computer": "Computer Science", "visual": "Visual Arts",
          "performing": "Performing Arts", "health": "Health Education", "language": "Language Activities",
          "kiswahili": "Kiswahili", "chinese": "Chinese", "literacy": "Literacy"}

_BOOKS = """
[PP1]
language: Mentor *|Storymoja Smart Beginners *
math: Made Familiar Mathematical Activities|Mentor Mathematical Activities|KLB Skillgrow Mathematical Activities|Moran First Steps Mathematical Activities
cre: Mentor * Activities
ire: Atfaal IRE
environmental: KLB Skillgrow *|Mentor *|Moran First Steps *
creative: Storymoja Know More *|Mentor *|Made Familiar *
[PP2]
language: Mentor *
math: Moran First Steps Mathematical Activities|Mentor Mathematical Activities|Made Familiar Mathematical Activities
cre: Longhorn * Activities
ire: Atfaal IRE
environmental: Mentor *|Moran First Steps *|KLB Skillgrow *
creative: Mentor *|Made Familiar *
[1]
english: Longhorn * Language Activities|Oxford New Progressive Primary *|Distinction * Language Activities|Mentor * Language Activities|Moran Skills in * Language Activities|KLB Lower Primary * Language Activities
kiswahili: EAEP Kiswahili Angaza Shughuli za Kiswahili|Oxford Kiswahili Dadisi|Longhorn Mwanga wa Kiswahili|Mentor Kielekezi cha Kiswahili|One Planet Kiswahili Milisi|KLB Kiswahili Activities
math: KLB Visionary *|Access and Learn Mathematical Activities|EAEP Great Minds Mathematical Activities|Storymoja Smart Beginners Mathematical Activities|Booklyst Master *|Moran Enjoy Mathematical Activities|Mentor Mathematical Activities|Longhorn Mathematical Activities|Distinction Mathematical Activities|Oxford Let's Do * Activities|Spotlight * Activities
cre: Moran Our Faith *|KLB Visionary CRE Activities|Hummingbird *|Distinction *|Longhorn *|Spotlight * Activities|Mentor * Activities
ire: Atfaal IRE
environmental: Moran Our World *|Highland *|EAEP Great Minds *|Longhorn *|Storymoja Smart Beginners *|Evangel *|Mentor *|Oxford Our Lives Today *
creative: Bookmark *
[2]
english: KLB Lower Primary * Language Activities|Oxford New Progressive Primary *|Moran Skills in * Language Activities|Mentor * Language Activities
kiswahili: Moran Stadi za Kiswahili, Shughuli za Lugha|Mentor Kielekezi cha Kiswahili|Oxford Kiswahili Dadisi|KLB Kiswahili Activities
math: Oxford Let's Do Mathematical Activities|MTP Mathematical Activities|Booklyst Master *|Mentor Mathematical Activities|Spotlight Mathematical Activities|Longhorn Mathematical Activities|Storymoja Smart Beginners Mathematical Activities|Moran Enjoy Mathematical Activities|Access and Learn Mathematical Activities
cre: MTP *|Mentor * Activities|KLB Visionary CRE Activities|Moran Our Faith *|Distinction *|Oxford Growing in Christ
environmental: Moran Our World *|Distinction *|Mentor *|Access and Learn *|Longhorn *
creative: Hummingbird *
[3]
english: Distinction * Language Activities|Longhorn * Language Activities|Oxford New Progressive Primary *|Spotlight * Language Activities|Moran Skills in * Language Activities|KLB Lower Primary * Language Activities
kiswahili: Moran Stadi za Kiswahili, Shughuli za Lugha|Mentor Kielekezi cha Kiswahili|Oxford Kiswahili Dadisi|Longhorn Mwanga wa Kiswahili|KLB Kiswahili Activities
math: Distinction Mathematical Activities|Spotlight * Activities|Booklyst Master *|Mentor Mathematical Activities|EAEP Great Minds *|MTP Mathematical Activities|Longhorn Mathematical Activities|Moran Enjoy Mathematical Activities|Storymoja Smart Beginners Mathematical Activities|Oxford Let's Do Mathematical Activities|KLB Visionary Mathematical Activities
cre: KLB Visionary CRE Activities|Spotlight *|Oxford Growing in Christ CRE Activities|Moran Our Faith *|Mentor * Activities|Longhorn * Activities|Distinction *
ire: Atfaal IRE
environmental: Moran Our World *|Mentor *|MTP *|Oxford Our Lives Today *|Spotlight *|Longhorn *
creative: Moran Beginning *|Doritex Champion *|Storymoja Know More *
[4]
english: Moran Skills in *|Access and Learn *|Longhorn *|Oxford New Progressive Primary *|Mentor *|Spotlight * Language Activities
kiswahili: Spotlight Kurunzi ya Kiswahili|Access Kiswahili Sahili|EAEP Akili Pevu Kiswahili Angaza|Mentor Kielekezi cha Kiswahili|Oxford Kiswahili Dadisi
social: Spotlight *|Mentor *|Oxford Evolving World *|Moran Our World *|MTP *
agriculture: Storymoja Smart Beginners *|MTP *|Longhorn *|Oxford *|Mentor *|Moran Beginning *|Spotlight *
science: Moran *|Spotlight *|Mentor *|MTP *|KLB Visionary *|Longhorn *|Distinction *|Oxford Everyday *|EAEP Super Minds *
math: Storymoja Smart Beginners *|Moran Enjoy *|Booklyst Master *|One Planet Express *|EAEP Super Minds *|Longhorn Mathematical Activities|KLB Visionary *|Distinction *|Mentor Mathematical Activities|Spotlight Mathematical Activities|Oxford Let's Do *
cre: KLB Visionary CRE Activities|Moran Our Faith *|EAEP Super Minds *|Mentor *|Longhorn *
ire: Atfaal IRE|Oxford New Beginning IRE
arts: Spotlight *|Longhorn *
french: Longhorn Méthode de Français|Mentor Français
[5]
english: Moran Skills in *|Queenex *|KLB Visionary *|Mentor *|EAEP Super Minds *|Spotlight *
kiswahili: Spotlight Kurunzi ya Kiswahili|KLB Visionary Kiswahili|Oxford Kiswahili Dadisi|Moran Stadi za Kiswahili|EAEP Kiswahili Angaza|Longhorn Mwanga wa Kiswahili
homescience: Mentor *|One Planet New Planet *|MTP *|KLB Visionary *
agriculture: MTP *|Herald Have Fun *|JKF Foundation *|KLB Visionary *|Mentor *|Storymoja Know More * Activities|Longhorn *|EAEP Super Minds *
science: EAEP Super Minds *|Spotlight *|MTP *|KLB Visionary *|Oxford Everyday *|Moran Masters *|One Planet New Planet *|Herald Have Fun *|Queenex *
math: Mentor *|EAEP Super Minds *|Oxford Let's Do *|Spotlight *|Longhorn *|KLB Visionary *|Moran Enjoy *
phe: Mentor *|Spotlight *|KLB Visionary *|Storymoja Know More *
artcraft: Bookmark *|KLB Visionary *|MTP *|Mentor *
music: Moran Beginning *|Spotlight *|JKF Foundation *|KLB Visionary *
ire: Spotlight IRE|KLB Visionary IRE
cre: One Planet CRE|EAEP Super Minds *|Longhorn CRE|Oxford Growing in Christ|KLB Visionary CRE
arabic: Mayamin *|Atfaal *
social: EAEP Super Minds *|Oxford Our Lives Today *|Mentor *|Spotlight *|Moran Roots *|Moran Our World *
french: Longhorn Méthode de Français|JKF Foundation *
chinese: One Planet Fluent Mandarin Chinese Activity Book
literacy: EAEP PKK Ekegusii N'ekiya|EAEP PKK Nifurahie Kigiriama|EAEP PKK Somo Ber (Dholuo)|EAEP PKK Tutanie Kikamba|EAEP PKK Kusung'al'le Lologooli|EAEP PKK Khusangalile Lubukusu
[6]
english: JKF Foundation *|Longhorn *|Spotlight *|Roots *|Moran Skills in *
kiswahili: Access Kiswahili Sahili|Mentor Kielekezi cha Kiswahili|One Planet Kiswahili Milisi|Moran Stadi za Kiswahili|EAEP Kiswahili Angaza
homescience: MTP *|Oxford Everyday *|KLB Visionary *
agriculture: MTP *|Oxford Modern *|Spotlight *|JKF Foundation *
science: Pezi *|One Planet New Planet *|Spotlight *|Moran *|Distinction *
math: Mentor *|Oxford Let's Do *|JKF Primary *
cre: Longhorn *|Oxford Growing in Christ|MTP *|Bookmark *
ire: Spotlight IRE|Oxford New Beginning IRE
music: Spotlight *|KLB Visionary *|Moran Beginning *
artcraft: Spotlight *|Mentor *
arabic: Mayamin *
french: Mentor *
phe: KLB Visionary *
social: KLB Visionary *|Spotlight *
[7]
english: Roots *|Spotlight *|MTP *|Oxford Head Start *|EAEP Smart Minds *|Moran Skills in *|KLB Top Scholar *
kiswahili: EAEP Akili Pevu Kiswahili|Moran Stadi za Kiswahili|Pezi Lainisha Kiswahili|KLB Top Scholar Kiswahili|Longhorn Mwanga wa Kiswahili
homescience: Distinction *|Storymoja Spark *|MTP *
agriculture: KLB Top Scholar *|JKF Foundation *|Evangel Enrich Yourself *|MTP *|Moran *|Pezi Streamline *|Spear Sharp *|Storymoja Spark *
integrated: Pezi Streamline *|EAEP Smart Minds *|Bookmark *|Distinction *|MTP *|Storymoja Spark *|Oxford Active *|Malezi Companion *
lifeskills: Distinction *|Spotlight *|Mentor * Education|Oxford Better Living *|Moran Thriving * Education
math: Mentor *|Longhorn *|One Planet Express *|EAEP Smart Minds *|Spotlight *|Oxford Active *
cre: KLB Top Scholar *|JKF Foundation *|Distinction *|MTP *|One Planet Knowing God|Oxford Alive *|Mentor *|Moran Love Thy Neighbour
ire: KLB Top Scholar *|Atfaal *
visual: KLB Top Scholar *|JKF Foundation *
arabic: Mayamin *
french: JKF Foundation *|Longhorn *
phe: Storymoja Spark Physical Education and Sports|Spotlight Physical Education and Sports
social: EAEP Smart Minds *|Spotlight *|Moran *
health: Mentor *|Oxford * in Action|EAEP Smart Minds *|Spotlight *
performing: Distinction *|MTP *|JKF Foundation *
business: Spotlight *|Mentor *|MTP *|Oxford * Today|Pezi Streamline *
pretech: Mentor *|Moran *|Oxford * Today|KLB Top Scholar *|One Planet *
computer: Longhorn *|Oxford * Today|Blue Mark *
[8]
english: Mentor *|Longhorn *|MTP *|Oxford Head Start *|Moran Skills in *|EAEP Smart Minds *|KLB Top Scholar *|Spotlight *
kiswahili: Mentor Kielekezi cha Kiswahili|Access Kiswahili Sahili|EAEP Akili Pevu Kiswahili|KLB Top Scholar Kiswahili|Spotlight Kurunzi ya Kiswahili|Longhorn Mwanga wa Kiswahili|Oxford Kiswahili Fasaha
homescience: MTP *|One Planet *|Mentor *
agriculture: Spear Sharp *|Longhorn *|Storymoja Spark *|Mentor *|Moran *|MTP *|Pezi Streamline *|Oxford * Today
math: Mentor *|Moran Choice *|Spotlight *|KLB Top Scholar *|EAEP Smart Minds *|Access *|Oxford Active *|Booklyst Master *|Longhorn *
cre: MTP *|Moran Love Thy Neighbour|Mentor *|Distinction *|Oxford Alive *|KLB Top Scholar *|One Planet Knowing God|EAEP Smart Minds *
ire: KLB Top Scholar *
visual: Bookmark *|KLB Top Scholar *|Mentor *
french: Longhorn *|Mentor *
phe: Moran Physical Education and Sports|Storymoja Spark Physical Education and Sports|Spotlight Physical Education and Sports|Pezi Streamline Physical Education and Sports
performing: Hummingbird *|Moran *
business: Oxford * Today|MTP *|Mentor *|EAEP Smart Minds *|Moran Trendy *
pretech: KLB Top Scholar *|Oxford Pre-Technical Today|Moran *|One Planet *|Spotlight *|Mentor *
computer: Modern Technology *|Longhorn *|Oxford * Today|KLB Top Scholar *
integrated: Longhorn *|Mentor *|Spotlight *|Pezi Streamline *|Oxford Active *|Moran *|Bookmark *|EAEP Smart Minds *
social: EAEP Superminds *|MTP *|Oxford Evolving World *|Longhorn *|Pezi Streamline *|Spear Sharp *|Mentor *
arabic: Mayamin *|KLB Top Scholar *|Atfaal *
[9]
english: Oxford Head Start *|EAEP Smart Minds *|Moran Skills in *|Booklyst Master *|KLB Top Scholar *|Storymoja Spark *|MTP *|Distinction *|Longhorn *|Access and Learn *
kiswahili: Spotlight Kurunzi ya Kiswahili|Access Kiswahili Sahili|KLB Top Scholar Kiswahili|Oxford Kiswahili Fasaha|Moran Stadi za Kiswahili|EAEP Akili Pevu Kiswahili|Mentor Kielekezi cha Kiswahili|Longhorn Mwanga wa Kiswahili
social: Longhorn *|EAEP Smart Minds *|Spear Sharp *|Mentor *|Access and Learn *|Oxford Evolving World *
agriculture: MTP *|Access and Learn *|Storymoja *|EAEP Smart Minds *|Oxford * Today|Healthy Planet *|Moran *|Mentor *|Spotlight *|KLB Top Scholar *
integrated: Highland Comprehensive *|EAEP Smart Minds *|Spotlight *|MTP *|Moran *|Mentor *|Storymoja Spark *|Distinction *|Longhorn *|One Planet New Planet *|Oxford Active *|Access and Learn *|Bookmark *
math: Oxford Active *|Mentor *|Booklyst Master *|Access *|Spotlight *|Moran Choice *|KLB Top Scholar *|Storymoja Spark *|Longhorn *
cre: EAEP Smart Minds *|MTP *|Longhorn *|Oxford Alive *|Mentor *
pretech: Spotlight *|Oxford *|Distinction *|Mentor *|Longhorn *|MTP *|Moran *|KLB Top Scholar *
ire: Atfaal IRE|KLB Top Scholar *
arts: Hummingbird * and Sports|Mentor * and Sports|Moran * and Sports|One Planet * and Sports|Distinction * and Sports|Spotlight * and Sports|Oxford * and Sports Today|Bookmark Creative Activities
french: Triomphe|Longhorn Français
arabic: Atfaal *
"""

# Checked in order, so "home science" is not read as "science".
_SUBJECTS = [("kiswahili|lugha", "kiswahili"), ("english", "english"), ("language", "language"), ("math|hisab", "math"),
             ("home *science", "homescience"), ("computer", "computer"), ("integrated", "integrated"), ("science", "science"),
             ("environment", "environmental"), ("social", "social"), ("islam|\\bire\\b", "ire"), ("christian|\\bcre\\b|religio", "cre"),
             ("agri", "agriculture"), ("pre.?tech", "pretech"), ("creative act", "creative"), ("creative", "arts"),
             ("art.*craft", "artcraft"), ("music", "music"), ("visual", "visual"), ("perform", "performing"),
             ("physical|\\bphe\\b", "phe"), ("health", "health"), ("life *skill", "lifeskills"), ("business", "business"),
             ("french", "french"), ("arabic", "arabic"), ("chinese", "chinese"), ("literacy|indigenous|mother", "literacy")]


def _catalogue():
    books, grade = {}, None
    for line in _BOOKS.strip().splitlines():
        if line.startswith("["):
            grade = line.strip("[]")
        else:
            key, titles = line.split(": ", 1)
            books.setdefault(grade, {})[key] = titles.split("|")
    return books


_CATALOGUE = _catalogue()


def suggestions(grade_label, subject_name):
    """Books for exactly this class and subject; [] when the list has none."""
    pp = re.search(r"(?:\bpp|pre-?primary)\s*([12])", grade_label or "", re.I)
    number = re.search(r"grade\s*(\d+)", grade_label or "", re.I)
    grade = f"PP{pp.group(1)}" if pp else number.group(1) if number else None
    subject = (subject_name or "").lower()
    if "sign" in subject or "ksl" in subject:
        return []
    key = next((k for pattern, k in _SUBJECTS if re.search(pattern, subject)), None)
    shelf = _CATALOGUE.get(grade, {})
    # Schools often say "Integrated Science" below Grade 7, and "Science" above it.
    if key in ("science", "integrated") and key not in shelf:
        key = "integrated" if key == "science" else "science"
    keys = [key]
    if key == "arts":  # one timetable subject, several books in Grades 4-8
        keys += ["artcraft", "music", "visual", "performing", "phe"]
    out = []
    for k in keys:
        for title in shelf.get(k, []):
            title = title.replace("*", _NAMES.get(k, ""))
            suffix = f", Grade {grade}" if not pp else f", {grade}"
            out.append(title + suffix)
    return out
