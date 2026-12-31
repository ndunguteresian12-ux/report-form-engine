"""Kiswahili learning area: shows page headings and labels in Kiswahili.
Changes only what is displayed, never what is stored."""
import re

_TEXT = dict(p.split("=", 1) for p in """Week=Juma|Wk=Juma|Lesson=Somo|Lesson No.=Somo|Lsn=Somo|Strand=Mada|Sub-Strand=Mada ndogo|Sub-strand=Mada ndogo
Learning Outcomes=Matokeo Maalum Yanayotarajiwa|Specific learning outcomes=Matokeo maalum yanayotarajiwa
Learning Experiences=Shughuli za Ujifunzaji|Key Inquiry Question(s)=Maswali Dadisi|Key inquiry question(s)=Maswali dadisi
Learning Resources=Nyenzo za Ujifunzaji|Learning resources=Nyenzo za ujifunzaji|Assessment Methods=Njia za Tathmini|Assessment=Tathmini
Reflection=Maoni|Reflection on the lesson=Maoni kuhusu somo|SCHEME OF WORK=MAAZIMIO YA KAZI|LESSON PLAN=ANDALIO LA SOMO
RECORD OF WORK COVERED=REKODI YA KAZI ILIYOFUNDISHWA|Teacher:=Mwalimu:|TSC No.:=Nambari ya TSC:|Subject:=Somo:|Learning area:=Eneo la kujifunza:
Learning area=Eneo la kujifunza|Grade:=Gredi:|Grade=Gredi|Term:=Muhula:|Year:=Mwaka:|Week:=Juma:|Lesson:=Somo:|Date=Tarehe|Time=Wakati|Roll=Idadi
Core competencies=Umilisi wa kimsingi|Values=Maadili|Pertinent and contemporary issues=Masuala mtambuko|Organisation of learning=Mpangilio wa ujifunzaji
Extended activity=Shughuli ya ziada|Work covered=Kazi iliyofundishwa|Signature=Sahihi|All weeks=Majuma yote|← Scheme=← Maazimio
📘 Lesson plans=📘 Maandalio ya masomo|🗒 Record of work=🗒 Rekodi ya kazi|Lesson plans=Maandalio ya masomo|Record of work=Rekodi ya kazi
Save changes=Hifadhi mabadiliko|💾 Save Changes=💾 Hifadhi Mabadiliko|Save record=Hifadhi rekodi|Saved.=Imehifadhiwa.|✅ Saved.=✅ Imehifadhiwa.
Print / Save as PDF=Chapisha / Hifadhi kama PDF|🖨 Print / Save as PDF=🖨 Chapisha / Hifadhi kama PDF|🖨 Print ✅=🖨 Chapisha ✅
+ Add a Lesson=+ Ongeza Somo|MID-TERM BREAK=LIKIZO FUPI|Mid-term break.=Likizo fupi.|END-TERM ASSESSMENT=TATHMINI YA MWISHO WA MUHULA
End-of-term assessments.=Tathmini za mwisho wa muhula.|CLOSING=KUFUNGA SHULE|Closing of school.=Kufunga shule.|This scheme has no lessons yet.=Maazimio haya bado hayana masomo.
Click any cell to edit. Scroll sideways to see all columns.=Bofya kisanduku chochote ili kuhariri. Sogeza kando kuona safu zote.
Edit any field freely — this is your own copy, changes here never affect the master template or other schools.=Hariri sehemu yoyote; hii ni nakala yako na mabadiliko hayaathiri shule nyingine.
Filled in from the staff records. An administrator can correct them there.=Imejazwa kutoka rekodi za wafanyakazi. Msimamizi anaweza kuirekebisha huko.|Scheme of Work=Maazimio ya Kazi|TSC Number=Nambari ya TSC|Teacher=Mwalimu|Learning Area:=Eneo la kujifunza:|OPENING=KUFUNGUA SHULE|Opening of school and opener assessment.=Kufungua shule na mtihani wa mwanzo wa muhula.""".replace("\n", "|").split("|"))

_QUOTED = {"'Remove this lesson?'": "'Ondoa somo hili?'", '"Remove lesson"': '"Ondoa somo"', "'Not saved yet'": "'Bado haijahifadhiwa'",
           "'Saved.'": "'Imehifadhiwa.'",
           "'Could not save. Your text is still here; check the connection or log in again in another tab.'":
           "'Haikuhifadhiwa. Maandishi yako bado yapo; angalia mtandao au ingia tena kwenye kichupo kingine.'"}

_PATTERNS = [(r"\bTerm (\d)", r"Muhula wa \1"), (r"\b(?:Grade|GRADE) (\d+)", r"Gredi ya \1"), (r">Week (\d)", r">Juma \1"),
             (r">Introduction \(5 minutes\)<", ">Utangulizi (dakika 5)<"), (r">Conclusion \(5 minutes\)<", ">Hitimisho (dakika 5)<"),
             (r">Lesson development \((\d+) minutes\)<", r">Ukuzaji wa somo (dakika \1)<"), (r">(\d+) minutes<", r">Dakika \1<"),
             (r"Mid-term break \((\d+) day\(s\) off this week\)\.", r"Likizo fupi (siku \1 juma hili).")]


def translate(subject, page):
    if not re.search("kiswahili|lugha", subject or "", re.I):
        return page
    parts = re.split(r"(<textarea.*?</textarea>)", page, flags=re.S)  # never touch typed or stored text
    for i, part in enumerate(parts):
        if i % 2:
            parts[i] = re.sub(r'aria-label="([^"]*)"', lambda m: f'aria-label="{_TEXT.get(m[1], m[1])}"', part)
            continue
        part = re.sub(r">([^<>]+)<", lambda m: f">{_TEXT[m[1].strip()]}<" if m[1].strip() in _TEXT else m[0], part)
        for old, new in [*_QUOTED.items()]:
            part = part.replace(old, new)
        for old, new in _PATTERNS:
            part = re.sub(old, new, part)
        parts[i] = part
    return "".join(parts)
