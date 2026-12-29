# ruff: noqa: RUF001  (the language table mirrors HandBrake's native names verbatim)
"""handbrake: the HandBrakeCLI invocation boundary (issue #97 phase 2).

Moved verbatim from encode.py and quality.py: binary discovery
(find_handbrake with its Windows install locations) and the command
builder (quality/CRF mode, the only encode mode). The RUNNER
(_encode_with_command, progress parsing, disk watchdog) stays engine-side:
it is pipeline logic that USES this command.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import TypedDict

HANDBRAKE_BINARY = "HandBrakeCLI"
PROBE_TIMEOUT = 60  # seconds


def find_handbrake() -> str | None:
    """Finds the HandBrakeCLI binary on this system.

    Returns:
        str | None: The path to the binary, or None if it was not found.
    """
    binary = shutil.which(HANDBRAKE_BINARY)
    if binary:
        return binary

    # common windows install locations
    for path in (
        r"C:\Program Files\HandBrake\HandBrakeCLI.exe",
        r"C:\Program Files (x86)\HandBrake\HandBrakeCLI.exe",
    ):
        if Path(path).is_file():
            return path
    return None


def output_muxer(output: Path) -> str:
    """Returns HandBrake's output container as an ffmpeg muxer name.

    HandBrake 1.6-1.10 pick the muxer from the extension through
    libhb/common.c's extension table (the generic m4v/mp4 rows resolve to
    av_mp4, mkv to av_mkv, webm to av_webm) and fall back to the CLI default
    preset's MP4 for every other extension (.mov, .ts, .m2ts, .avi, .3gp,
    .3g2, ...). HandBrake 1.11 added a MOV row whose av_mov muxer cannot
    carry AV1 (pre-existing issue #1005), so a `.mov` source fails at
    HandBrake's final encode before any output exists; an AV1 output that
    reaches the remux is the MP4 HandBrake 1.6-1.10 wrote, so `.mov` maps
    to mp4 here. ffmpeg's own suffix-derived muxer disagrees for several
    extensions (.m4v -> ipod, .3gp -> 3gp, .ts -> mpegts, .avi -> avi) and
    some reject AV1, so the disposition remux pins `-f` to this muxer
    instead of letting ffmpeg guess from the temp name. Its MP4 container is
    the ISO base media (ISOBFF) family whose muxer requires an enabled first
    subtitle track.

    Args:
        output (Path): The encoded output path.

    Returns:
        str: The muxer name: "matroska", "webm" or "mp4".
    """
    suffix = output.suffix.lower()
    if suffix == ".mkv":
        return "matroska"
    if suffix == ".webm":
        return "webm"
    return "mp4"


# HandBrake 1.11.2's libhb/lang.c table (languages[]), one row per line:
# English name | native name | ISO 639-1 | ISO 639-2/T | ISO 639-2/B | obsolete
# 2-letter code. The maps below mirror lang_for_code2 (source stream tags: only
# the 639-2/T and /B fields of the first three lowercased characters are known,
# everything else is "und") and lang_lookup (CLI filter entries match any
# field, English/native names, 2-letter codes and obsolete aliases; an unknown
# entry resolves to HandBrake's "any").
_LANGUAGE_TABLE = """
Unknown|||und||
Afar|Qafar|aa|aar||
Abkhaz|Аԥсуа бызшәа|ab|abk||
Afrikaans|Afrikaans|af|afr||
Akan|Akan|ak|aka||
Albanian|shqip|sq|sqi|alb|
Amharic|አማርኛ|am|amh||
Arabic|العربية|ar|ara||
Aragonese|aragonés|an|arg||
Armenian|Հայերեն|hy|hye|arm|
Assamese|অসমীয়া|as|asm||
Avar|магӏарул мацӏ|av|ava||
Avestan||ae|ave||
Aymara|Aymar aru|ay|aym||
Azerbaijani|Azərbaycan­ılı|az|aze||
Bashkir|Башҡорт|ba|bak||
Bambara|Bamana|bm|bam||
Basque|euskara|eu|eus|baq|
Belarusian|Беларуская|be|bel||
Bengali|Bangla|bn|ben||
Bihari||bh|bih||
Bislama|Bislama|bi|bis||
Bosnian|bosanski|bs|bos||
Breton|brezhoneg|br|bre||
Bulgarian|български|bg|bul||
Burmese|ဗမာ|my|mya|bur|
Catalan|català|ca|cat||
Chamorro|Finu' Chamorro|ch|cha||
Chechen|Нохчийн Мотт|ce|che||
Chinese|中文|zh|zho|chi|
Church Slavonic||cu|chu||
Chuvash|Чӑвашла|cv|chv||
Cornish|kernewek|kw|cor||
Corsican|Corsu|co|cos||
Cree||cr|cre||
Croatian|hrvatski|hr|hrv||
Croatian|hrvatski||hrv|scr|
Czech|čeština|cs|ces|cze|
Danish|dansk|da|dan||
Divehi|ދިވެހިބަސް|dv|div||
Dutch|Nederlands|nl|nld|dut|
Dzongkha|རྫོང་ཁ|dz|dzo||
English|English|en|eng||
Esperanto|esperanto|eo|epo||
Estonian|eesti|et|est||
Ewe|eʋegbe|ee|ewe||
Faroese|føroyskt|fo|fao||
Fijian|Na Vosa Vakaviti|fj|fij||
Finnish|suomi|fi|fin||
French|Francais|fr|fra|fre|
Filipino|Wikang Filipino||fil||
Western Frisian|Frysk|fy|fry||
Fulah|Fulah|ff|ful||
Georgian|ქართული|ka|kat|geo|
German|Deutsch|de|deu|ger|
Gaelic (Scots)|Gàidhlig|gd|gla||
Galician|galego|gl|glg||
Manx|Gaelg|gv|glv||
Greek, Modern|Ελληνικά|el|ell|gre|
Greenlandic|Kalaallisut|kl|kal||
Guarani|Avañe’ẽ|gn|grn||
Gujarati|ગુજરાતી|gu|guj||
Haitian||ht|hat||
Hausa|Hausa|ha|hau||
Hebrew|עברית|he|heb||iw
Herero|Otjiherero|hz|her||
Hindi|हिंदी|hi|hin||
Hiri Motu||ho|hmo||
Hungarian|magyar|hu|hun||
Igbo|Igbo|ig|ibo||
Icelandic|íslenska|is|isl|ice|
Ido||io|ido||
Inuktitut|Inuktitut|iu|iku||
Interlingue||ie|ile||
Interlingua||ia|ina||
Indonesian|Bahasa Indonesia|id|ind||in
Inupiaq||ik|ipk||
Irish|Gaeilge|ga|gle||
Italian|italiano|it|ita||
Javanese|Basa Jawa|jv|jav||jw
Japanese|日本語|ja|jpn||
Kannada||kn|kan||
Kashmiri|کٲشُر|ks|kas||
Kanuri|Kanuri|kr|kau||
Kazakh|қазақ тілі|kk|kaz||
Central Khmer|ភាសាខ្មែរ|km|khm||
Kikuyu|Gikuyu|ki|kik||
Kinyarwanda|Kinyarwanda|rw|kin||
Kirghiz|قىرعىزچا|ky|kir||
Komi|Коми кыв|kv|kom||
Kongo|Kikongo|kg|kon||
Korean|한국어|ko|kor||
Kuanyama|Oshikwanyama|kj|kua||
Kurdish|کوردی|ku|kur||
Lao|ລາວ|lo|lao||
Latin|lingua latīna|la|lat||
Latvian|latviešu|lv|lav||
Limburgish|Limburgs|li|lim||
Lingala|lingála|ln|lin||
Lithuanian|lietuvių|lt|lit||
Luxembourgish|Lëtzebuergesch|lb|ltz||
Luba-Katanga|Tshiluba|lu|lub||
Ganda|Luganda|lg|lug||
Macedonian|македонски|mk|mkd|mac|
Marshallese|Kajin M̧ajeļ|mh|mah||
Malayalam|മലയാളം|ml|mal||
Maori|Reo Māori|mi|mri|mao|
Marathi|मराठी|mr|mar||
Malay|Bahasa Melayu|ms|msa|may|
Malagasy|Malagasy|mg|mlg||
Maltese|Malti|mt|mlt||
Moldavian|limba moldovenească|mo|mol||
Mongolian|Монгол хэл|mn|mon||
Nauruan|dorerin Naoero|na|nau||
Navajo|Diné bizaad|nv|nav||
Ndebele, South|Nrebele|nr|nbl||
Ndebele, North|isiNdebele|nd|nde||
Ndonga|Oshindonga|ng|ndo||
Nepali|नेपाली|ne|nep||
Norwegian Nynorsk|nynorsk|nn|nno||
Norwegian Bokmål|norsk bokmål|nb|nob||
Norwegian|norsk|no|nor||
Nuosu|ꆈꌠ꒿|ii|iii||
Chewa|Nyanja|ny|nya||
Occitan (post 1500); Provençal|Occitan|oc|oci||
Ojibwe|ᐊᓂᔑᓈᐯᒧᐎᓐ|oj|oji||
Oriya|ଓଡ଼ିଆ|or|ori||
Oromo|Oromoo|om|orm||
Ossetian; Ossetic|Ирон æвзаг|os|oss||
Persian|فارسی|fa|fas|per|
Pali|Pāli|pi|pli||
Polish|polski|pl|pol||
Portuguese|Portugues|pt|por||
Punjabi|ਪੰਜਾਬੀ|pa|pan||
Pashto|پښتو|ps|pus||
Quechua|runasimi|qu|que||
Romanian|română|ro|ron|rum|
Romansh|rumantsch|rm|roh||
Rundi|Ikirundi|rn|run||
Russian|русский|ru|rus||
Samoan|Gagana fa'a Sāmoa|sm|smo||
Sango|Sängö|sg|sag||
Sanskrit|संस्कृत|sa|san||
Sardinian|sardu|sc|srd||
Serbian|srpski|sr|srp|scc|
Sinhala|සිංහල|si|sin||
Slovak|slovenčina|sk|slk|slo|
Slovenian|slovenščina|sl|slv||
Northern Sami|davvisámegiella|se|sme||
Shona|chiShona|sn|sna||
Sindhi|سنڌي|sd|snd||
Somali|Soomaali|so|som||
Sotho, Southern|Sesotho|st|sot||
Spanish|español|es|spa||
Swati|Siswati|ss|ssw||
Sundanese|Basa Sunda|su|sun||
Swahili|Kiswahili|sw|swa||
Swedish|svenska|sv|swe||
Tahitian|Reo Tahiti|ty|tah||
Tajik|Тоҷикӣ|tg|tgk||
Tamil|தமிழ்|ta|tam||
Tatar|Татар|tt|tat||
Telugu|తెలుగు|te|tel||
Tagalog|Katagalugan|tl|tgl||
Thai|ไทย|th|tha||
Tibetan|བོད་ཡིག|bo|bod|tib|
Tigrinya|ትግርኛ|ti|tir||
Tonga (Tonga Islands)|lea fakatonga|to|ton||
Tswana|Setswana|tn|tsn||
Tsonga|Xitsonga|ts|tso||
Turkmen|Türkmen dili|tk|tuk||
Turkish|Türkçe|tr|tur||
Twi||tw|twi||
Ukrainian|українська|uk|ukr||
Urdu|اُردو|ur|urd||
Uyghur|ئۇيغۇرچە|ug|uig||
Uzbek|O'zbekcha|uz|uzb||
Venda|Tshivenḓa|ve|ven||
Vietnamese|Tiếng Việt|vi|vie||
Volapük|Volapük|vo|vol||
Welsh|Cymraeg|cy|cym|wel|
Walloon|Walon|wa|wln||
Wolof|Wolof|wo|wol||
Xhosa|isiXhosa|xh|xho||
Yiddish|ייִדיש|yi|yid||ji
Yoruba|Èdè Yorùbá|yo|yor||
Zhuang|Vahcuengh|za|zha||
Zulu|isiZulu|zu|zul||
"""

_LANG_BY_CODE: dict[str, str] = {}
_LANG_BY_ALIAS: dict[str, str] = {"any": "any", "yy": "any"}
for _row in _LANGUAGE_TABLE.strip().splitlines():
    _eng, _native, _iso1, _iso2, _iso2b, _obsolete = _row.split("|")
    for _code in (_iso2, _iso2b):
        if _code:
            _LANG_BY_CODE.setdefault(_code, _iso2)
    for _alias in (_eng, _native, _iso1, _iso2, _iso2b, _obsolete):
        if _alias:
            _LANG_BY_ALIAS.setdefault(_alias.lower(), _iso2)


def canonical_language(tag: str) -> str:
    """Resolves a source stream's language tag like HandBrake's lang_for_code2.

    HandBrake lowercases the first three characters and matches only the ISO
    639-2/T and /B fields of its lang.c table; a 2-letter tag, a BCP 47 tag
    whose first three characters are not a 639-2 code such as 'en-US' or
    'cmn-Hans', an obsolete 2-letter code such as 'iw' or an unknown 3-letter
    code becomes 'und'. A 639-2 prefix such as 'eng-US' resolves to 'eng', and
    deprecated 'scr' (an obsolete ISO 639-2/B code in the table) matches
    Croatian and resolves to 'hrv'.

    Args:
        tag (str): The raw ffprobe language tag.

    Returns:
        str: The canonical ISO 639-2/T code, or 'und'.
    """
    code = tag[:3].lower()
    if code == "any":
        return "any"
    return _LANG_BY_CODE.get(code, "und")


def lookup_language(entry: str) -> str:
    """Resolves one language filter entry like HandBrake's lang_lookup.

    HandBrake's CLI matches a single entry case-insensitively against ISO
    639-1, ISO 639-2/T and /B codes, English and native names and the obsolete
    2-letter aliases, and stores the ISO 639-2/T code; an unknown entry
    resolves to the pseudo-language 'any' (every track matches). Like the CLI
    it does not trim: configured entries go through resolved_language_filter
    first, which trims and resolves them once.

    Args:
        entry (str): One entry as HandBrake's CLI receives it.

    Returns:
        str: The canonical ISO 639-2/T code, or 'any'.
    """
    return _LANG_BY_ALIAS.get(entry.lower(), "any")


def resolved_language_filter(entries: list[str] | None) -> list[str]:
    """Resolves a configured language filter to the codes HandBrake receives.

    The configured list becomes one comma-joined --audio-lang-list or
    --subtitle-lang-list argument that HandBrake splits on commas outside
    quotes and resolves with lang_lookup. Resolving each entry here once
    (surrounding whitespace trimmed, blank entries dropped, then
    lookup_language) keeps a name with a comma ("Greek, Modern") from being
    split and makes the canonical codes handed to HandBrake the same ones the
    pipeline compares against; an unknown entry stays HandBrake's "any".

    Args:
        entries (list | None): The configured filter, or None/empty for all.

    Returns:
        list[str]: ISO 639-2/T codes (or "any") in configured order.
    """
    if not entries:
        return []
    resolved: list[str] = []
    for entry in entries:
        trimmed = entry.strip()
        if trimmed:
            resolved.append(lookup_language(trimmed))
    return resolved


def tag_lookup_language(tag: str) -> str:
    """Resolves a source stream tag by name, including a BCP 47 prefix.

    HandBrake scans source tags with lang_for_code2 (canonical_language), so
    a 2-letter tag, a BCP 47 tag whose first three characters are not a
    639-2 code (such as 'en-US' or 'cmn-Hans') and an unknown 3-letter code
    become "und" and a language filter naming that language no longer
    matches them. This resolves the tag itself through lang_lookup so the
    expectation can still see that the tag names a filtered language: "en"
    and "en-US"/"en_US" (via their prefix) name "eng"; a 639-2 prefix such as
    "eng-US" names "eng" and an obsolete 639-2/B code such as "scr" names
    "hrv"; an unknown tag stays "any".

    Args:
        tag (str): The raw ffprobe language tag.

    Returns:
        str: The ISO 639-2/T code the tag names, or "any" when it names none.
    """
    lowered = tag.strip().lower()
    if not lowered:
        return "any"
    resolved = lookup_language(lowered)
    if resolved != "any":
        return resolved
    prefix = lowered.replace("_", "-").split("-", 1)[0]
    if prefix != lowered:
        return lookup_language(prefix)
    return "any"


def build_encode_command(
    binary: str,
    input_file: Path,
    output_file: Path,
    crf: int,
    encoder: str,
    encoder_preset: str,
    crop: tuple[int, int, int, int] | None = None,
    encoder_threads: int | None = None,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
) -> list[str]:
    """Builds the HandBrakeCLI command for a quality-driven encode.

    The quality is set via --quality (CRF) and the speed via --encoder-preset.

    Args:
        binary (str): Path to the HandBrakeCLI binary.
        input_file (Path): The file to re-encode.
        output_file (Path): The target file.
        crf (int): The CRF quality value.
        encoder (str): The video encoder, e.g. 'svt_av1'.
        encoder_preset (str): The encoder speed preset to encode at.
        crop (tuple | None): Crop bars (top, bottom, left, right) to remove
            baked-in black bars. None keeps the source resolution.
        encoder_threads (int | None): Thread limit for the encoder
            (None = no limit). Keeps cores free for other work.
        audio_languages (list | None): Language filter entries (codes, names)
            resolved to ISO 639-2/T codes with resolved_language_filter;
            None/empty (or only blank entries) keeps every language (the
            default). The flag pair travels together: --audio-lang-list alone
            sets selection to first.
        subtitle_languages (list | None): Same, for subtitle tracks.

    The container follows the source's extension (an .mkv source pins
    av_mkv; anything else is muxed by its own extension) so a file's bytes
    and its name never disagree; the 1:1 check verifies what the muxer kept.

    Returns:
        list[str]: The command as argument list.
    """
    command = [
        binary,
        "--input",
        str(input_file),
        "--output",
        str(output_file),
        "--encoder",
        encoder,
        "--encoder-preset",
        encoder_preset,
        "--quality",
        str(crf),
    ]
    if encoder_threads is not None:
        # HandBrakeCLI has no thread flag, and SVT-AV1 has no `threads`
        # option: --encopts pairs go to svt_av1_enc_parse_parameter, which
        # would silently ignore `threads=N` (issue #21). SVT-AV1's `pin`
        # restricts execution to the first N cores, which is what the cap
        # means here.
        command += ["--encopts", f"pin={encoder_threads}"]
    if crop is not None:
        top, bottom, left, right = crop
        # HandBrake crop order is top:bottom:left:right
        command += ["--crop", f"{top}:{bottom}:{left}:{right}"]
    else:
        # keep the source resolution: HandBrake's auto-crop would letterbox
        # crops break the VMAF comparison (dimension mismatch) and change
        # the output resolution of the library
        command += ["--crop", "0:0:0:0"]
    if input_file.suffix.lower() == ".mkv":
        # the container is PINNED for MKV sources: an explicit muxer cannot
        # drift from the output name (issue #240). A non-MKV source keeps
        # the extension-derived muxer (bytes and name must agree), and the
        # 1:1 check catches whatever that muxer drops silently - a dropped
        # track fails the encode's verification and blocks the swap
        # (review finding 3).
        command += ["-f", "av_mkv"]
    command += [
        # keep all audio and subtitle tracks, copy audio => no quality loss
        "--all-audio",
        "--all-subtitles",
        "--aencoder",
        "copy",
        # the passthru mask: every codec HandBrake 1.6-1.11 can pass through
        # untouched; a track outside it falls to the LOSSLESS fallback
        # (flac24 preserves the samples; aac would re-encode a track we
        # claim to copy; copy:pcm is deliberately absent - it exists only
        # in 1.11+ and an unknown name fails the whole job)
        "--audio-copy-mask",
        "copy:aac,copy:ac3,copy:dts,copy:dtshd,copy:eac3,copy:flac,copy:alac,"
        "copy:mp2,copy:mp3,copy:opus,copy:truehd,copy:vorbis",
        "--audio-fallback",
        "flac24",
        # chapters survive the encode
        "--markers",
        "--optimize",  # web optimized => mp4/mkv file can start streaming
    ]
    # language filters (issue #240): the reference preset's lists, now
    # config keys. The flags MUST travel together with --all-audio /
    # --all-subtitles: --audio-lang-list alone sets the selection
    # behaviour to 'first', which would drop every track after the first.
    audio_filter = resolved_language_filter(audio_languages)
    if audio_filter:
        command += ["--audio-lang-list", ",".join(audio_filter)]
    subtitle_filter = resolved_language_filter(subtitle_languages)
    if subtitle_filter:
        command += ["--subtitle-lang-list", ",".join(subtitle_filter)]
    return command


# HandBrake 1.6 is the first release whose SVT-AV1 encoder id is 'svt_av1';
# older builds only know 'svt_av1_10bit' / 'x265', so asking for svt_av1
# fails as an argument error mid-run instead of at preflight.
MIN_HANDBRAKE_VERSION = "1.6"


def handbrake_version(binary: str) -> str | None:
    """Returns the HandBrakeCLI version string, or None when unreadable.

    Args:
        binary (str): Path to the HandBrakeCLI binary.

    Returns:
        str | None: The version line, or None when the probe failed.
    """
    try:
        proc = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            timeout=PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (proc.stdout + proc.stderr).decode(errors="replace").strip()
    return text.splitlines()[0] if text else None


def supports_svt_av1(binary: str) -> bool:
    """Reports whether this HandBrakeCLI knows the svt_av1 encoder id.

    The encoder list is the only honest test: a version string can be
    backported, while the list is what HandBrake will actually accept.

    Args:
        binary (str): Path to the HandBrakeCLI binary.

    Returns:
        bool: True when 'svt_av1' is among the available encoders.
    """
    try:
        proc = subprocess.run(
            [binary, "--encoder-preset-list", "svt_av1"],
            capture_output=True,
            timeout=PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    # the preset list lands on stderr in real builds (libhb writes its banner
    # and the list to stderr; stdout stays empty — found by the container
    # smoke test, issue #165), so probe the MERGED output like the version
    # probe does
    presets = (proc.stdout + proc.stderr).decode(errors="replace").split()
    # an unknown encoder id answers with only the generic 'auto' preset
    return any(preset and preset != "auto" for preset in presets)


# HandBrake's progress line, e.g.
#   Encoding: task 1 of 1, 42.31 % (123.45 fps, avg 120.00 fps, ETA 00h12m34s)
# The percent, the two frame rates and the ETA are one external fact: the one
# parser lives here beside the command builder, and the runner in
# engine/pipeline.py only consumes it (issue #631).
_PROGRESS_LINE = re.compile(
    r"Encoding:.*?(?P<percent>\d{1,3}\.\d{2})\s*%"
    r"(?:.*?\((?P<fps>\d+(?:\.\d+)?)\s*fps,\s*avg\s+(?P<avg_fps>\d+(?:\.\d+)?)\s*fps"
    r"(?:,\s*ETA\s+(?P<eta_h>\d+)h(?P<eta_m>\d+)m(?P<eta_s>\d+)s)?)?"
)


class ProgressFacts(TypedDict):
    """The facts one HandBrake progress line reports (issue #631)."""

    percent: float
    fps: float | None
    avg_fps: float | None
    eta_seconds: int | None


def parse_progress_line(line: str) -> ProgressFacts | None:
    """Parses one HandBrake progress line into its reported facts.

    The line carries everything the dashboard shows for the final encode —
    percent, current fps, average fps and the ETA — and HandBrake omits the
    parenthesised block on some builds. A line with no percent is not a
    progress line (a banner or a log line), so it returns None; a line with a
    percent but no parenthesised block returns the percent with null fields
    rather than crashing or inventing numbers.

    Args:
        line (str): One stdout line (already split on ``\\r``/``\\n``).

    Returns:
        ProgressFacts | None: ``{"percent", "fps", "avg_fps", "eta_seconds"}``
            or None when the line carries no percent. ``fps``/``avg_fps``/
            ``eta_seconds`` are None when the line does not print them.
    """
    match = _PROGRESS_LINE.search(line)
    if match is None:
        return None
    eta: int | None = None
    if match.group("eta_h") is not None:
        eta = (
            int(match.group("eta_h")) * 3600
            + int(match.group("eta_m")) * 60
            + int(match.group("eta_s"))
        )
    return {
        "percent": float(match.group("percent")),
        "fps": float(match.group("fps")) if match.group("fps") is not None else None,
        "avg_fps": (float(match.group("avg_fps")) if match.group("avg_fps") is not None else None),
        "eta_seconds": eta,
    }
