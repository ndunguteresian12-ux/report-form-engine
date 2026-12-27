"""Learner's books suggested in the scheme builder, by grade and subject.

Source: KICD List of Approved Learning Materials, PP1-Grade 9 (December 2024),
copy at educationnews.co.ke. Grade 9 subjects other than English and Kiswahili
come from secondary summaries of that list: check them against KICD's Orange Book.
A selection only; teachers can type any other title.
"""
# "*" stands for the subject name, so "Mentor *" reads "Mentor Mathematics".
_NAMES = {"english": "English", "mathematics": "Mathematics", "science": "Integrated Science",
          "social": "Social Studies", "religious": "CRE", "agriculture": "Agriculture",
          "creative": "Creative Arts", "environmental": "Environmental Activities",
          "pretechnical": "Pre-Technical Studies", "kiswahili": "Kiswahili"}

_BOOKS = {
    1: {"english": "Longhorn *;Oxford New Progressive Primary *;Distinction *;Mentor *;Moran Skills in *;KLB Lower Primary *",
        "kiswahili": "Kiswahili Angaza (EAEP);Oxford Kiswahili Dadisi;Longhorn Mwanga wa Kiswahili;Mentor Kielekezi cha Kiswahili;One Planet Kiswahili Milisi;KLB Kiswahili Activities",
        "mathematics": "KLB Visionary *;Mentor *;Longhorn *;Oxford Let's Do *;Spotlight *;Moran Enjoy *",
        "environmental": "Moran Our World *;Mentor *;Longhorn *;Oxford Our Lives Today *;EAEP Great Minds *",
        "religious": "Moran Our Faith *;KLB Visionary *;Mentor *;Longhorn *;Spotlight *",
        "creative": "Bookmark Creative Activities"},
    2: {"english": "KLB Lower Primary *;Oxford New Progressive Primary *;Moran Skills in *;Mentor *",
        "kiswahili": "Moran Stadi za Kiswahili;Mentor Kielekezi cha Kiswahili;Oxford Kiswahili Dadisi;KLB Kiswahili Activities",
        "mathematics": "Mentor *;Oxford Let's Do *;Spotlight *;Longhorn *;Moran Enjoy *",
        "environmental": "Moran Our World *;Mentor *;Longhorn *;Distinction *",
        "religious": "Moran Our Faith *;KLB Visionary *;Mentor *;Oxford Growing in Christ",
        "creative": "Hummingbird Creative Activities"},
    3: {"english": "Longhorn *;Oxford New Progressive Primary *;Spotlight *;Moran Skills in *;KLB Lower Primary *",
        "kiswahili": "Moran Stadi za Kiswahili;Mentor Kielekezi cha Kiswahili;Oxford Kiswahili Dadisi;Longhorn Mwanga wa Kiswahili;KLB Kiswahili Activities",
        "mathematics": "Mentor *;KLB Visionary *;Longhorn *;Oxford Let's Do *;Spotlight *",
        "environmental": "Moran Our World *;Mentor *;Longhorn *;Spotlight *;Oxford Our Lives Today *",
        "religious": "KLB Visionary *;Spotlight *;Mentor *;Moran Our Faith *",
        "creative": "Moran Beginning Creative Activities;Storymoja Know More Creative Activities;Doritex Champion Creative Activities"},
    4: {"english": "Moran Skills in *;Longhorn *;Oxford New Progressive Primary *;Mentor *;Spotlight *",
        "kiswahili": "Spotlight Kurunzi ya Kiswahili;Access Kiswahili Sahili;EAEP Kiswahili Angaza;Mentor Kielekezi cha Kiswahili;Oxford Kiswahili Dadisi",
        "mathematics": "Mentor *;KLB Visionary *;Spotlight *;Oxford Let's Do *;Longhorn *",
        "science": "Mentor Science and Technology;KLB Visionary Science and Technology;Spotlight Science and Technology;Longhorn Science and Technology;Oxford Everyday Science and Technology",
        "social": "Spotlight *;Mentor *;Oxford Evolving World *;Moran Our World *",
        "agriculture": "Mentor *;Longhorn *;Oxford *;Spotlight *;Moran Beginning *",
        "religious": "KLB Visionary *;Moran Our Faith *;Mentor *;Longhorn *",
        "creative": "Spotlight *;Longhorn *"},
    5: {"english": "KLB Visionary *;Mentor *;Spotlight *;Moran Skills in *",
        "kiswahili": "Spotlight Kurunzi ya Kiswahili;KLB Visionary Kiswahili;Oxford Kiswahili Dadisi;Moran Stadi za Kiswahili;Longhorn Mwanga wa Kiswahili",
        "mathematics": "Mentor *;KLB Visionary *;Spotlight *;Oxford Let's Do *;Longhorn *",
        "science": "KLB Visionary Science and Technology;Spotlight Science and Technology;Oxford Everyday Science and Technology",
        "social": "Mentor *;Spotlight *;Oxford Our Lives Today *;EAEP Super Minds *",
        "agriculture": "Mentor *;KLB Visionary *;Longhorn *;MTP *",
        "religious": "KLB Visionary *;Longhorn *;Oxford Growing in Christ"},
    6: {"english": "JKF Foundation *;Longhorn *;Spotlight *;Moran Skills in *",
        "kiswahili": "Access Kiswahili Sahili;Mentor Kielekezi cha Kiswahili;One Planet Kiswahili Milisi;Moran Stadi za Kiswahili;EAEP Kiswahili Angaza",
        "mathematics": "Mentor *;Oxford Let's Do *;JKF Primary *",
        "science": "Spotlight Science and Technology;Moran Science and Technology;Pezi Science and Technology",
        "social": "KLB Visionary *;Spotlight *",
        "agriculture": "Spotlight *;JKF Foundation *;MTP *;Oxford Modern *",
        "religious": "Longhorn *;Oxford Growing in Christ;MTP *"},
    7: {"english": "Oxford Head Start *;Spotlight *;KLB Top Scholar *;Moran Skills in *;EAEP Smart Minds *",
        "kiswahili": "EAEP Akili Pevu Kiswahili;Moran Stadi za Kiswahili;KLB Top Scholar Kiswahili;Longhorn Mwanga wa Kiswahili",
        "mathematics": "Mentor *;Spotlight *;Longhorn *;Oxford Active *;EAEP Smart Minds *",
        "science": "MTP *;Storymoja Spark *;Oxford Active *;EAEP Smart Minds *",
        "social": "Spotlight *;Moran *;EAEP Smart Minds *",
        "pretechnical": "Mentor *;Moran *;KLB Top Scholar *",
        "agriculture": "KLB Top Scholar *;Moran *;MTP *",
        "religious": "Mentor *;KLB Top Scholar *;Moran Love Thy Neighbour CRE"},
    8: {"english": "Mentor *;Longhorn *;Oxford Head Start *;KLB Top Scholar *",
        "kiswahili": "Mentor Kielekezi cha Kiswahili;Spotlight Kurunzi ya Kiswahili;KLB Top Scholar Kiswahili",
        "mathematics": "Mentor *;Spotlight *;KLB Top Scholar *;Moran Choice *;Longhorn *",
        "science": "Mentor *;Longhorn *;Spotlight *;Oxford Active *",
        "social": "Mentor *;Longhorn *;Oxford Evolving World *",
        "pretechnical": "Mentor *;Spotlight *;KLB Top Scholar *",
        "agriculture": "Mentor *;Longhorn *;Moran *",
        "religious": "Mentor *;KLB Top Scholar *;Moran Love Thy Neighbour CRE"},
    9: {"english": "Oxford Head Start *;EAEP Smart Minds *;Moran Skills in *;KLB Top Scholar *;Longhorn *",
        "kiswahili": "Spotlight Kurunzi ya Kiswahili;Access Kiswahili Sahili;KLB Top Scholar Kiswahili;Mentor Kielekezi cha Kiswahili",
        "mathematics": "Mentor *;Spotlight *;Moran Choice *;KLB Top Scholar *",
        "science": "Mentor *;Spotlight *;Longhorn *;MTP *",
        "social": "KLB Top Scholar *",
        "pretechnical": "Mentor *;Spotlight *;Oxford *",
        "agriculture": "Mentor *;Spotlight *;MTP *;Oxford *Today",
        "religious": "Mentor *;Longhorn *;MTP *",
        "creative": "Spotlight Creative Arts and Sports;Moran Creative Arts and Sports;Hummingbird Creative Arts and Sports"},
}


def suggestions(grade_number, subject_key):
    names = _BOOKS.get(grade_number, {}).get(subject_key, "")
    if not names:
        return []
    name = _NAMES.get(subject_key, "")
    if subject_key == "creative" and grade_number < 4:
        name = "Creative Activities"
    out = []
    for title in names.replace("*Today", "* Today").split(";"):
        title = title.replace("*", name)
        if subject_key == "kiswahili":
            out.append(f"{title}, Kitabu cha Mwanafunzi Gredi ya {grade_number}")
        else:
            out.append(f"{title} Learner's Book Grade {grade_number}")
    return out
