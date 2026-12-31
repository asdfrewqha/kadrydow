#!/usr/bin/env python3
"""Исходник фильма -> лёгкая копия для хранения и анализа. Без стиллов. Нужны только Python 3 и ffmpeg.

  python3 сжать_фильмы.py КУДА ФИЛЬМ_ИЛИ_ПАПКА [ещё ...]
  python3 сжать_фильмы.py КУДА ПАПКА --без-титров      не сохранять кадры титров

Результат:
  КУДА/<имя>/<имя>.mkv          H.264, ширина до 854, CRF 26, родная частота кадров; все звуковые дорожки
                                (AAC, моно, 48 кГц, 64 кбит/с), все субтитры и главы
  КУДА/<имя>/Дорожки/           звук и субтитры, лежавшие рядом с фильмом
  КУДА/<имя>/проверка.json      результаты проверок
  КУДА/Кадры_титров/<имя>/      open (первые 15 минут) и full (последние 20): кадр в секунду, не шире 1920,
                                имя файла = секунда фильма
HDR переводится в обычные цвета (нужен ffmpeg с фильтром zscale). Фильм без звука сжимается с пометкой в проверка.json.
Исходники только читаются, ничего не удаляется. Готовые фильмы при повторном запуске пропускаются."""
import sys, os, json, glob, shutil, time, subprocess as sp
os.environ["PATH"] += os.pathsep + "/opt/homebrew/bin" + os.pathsep + "/usr/local/bin"
VIDEO = {".mkv", ".mp4", ".mov", ".avi", ".ts", ".m2ts", ".mpg", ".mpeg", ".m4v", ".wmv", ".webm", ".mxf"}
SUBS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup", ".stl"}
AUDIO = {".ac3", ".eac3", ".dts", ".aac", ".m4a", ".mka", ".flac", ".wav", ".mp3", ".ogg", ".thd"}
WIDTH, CRF, HEAD, TAIL = 854, "26", 900, 1200
SOUND = ["-c:a", "aac", "-ac", "1", "-ar", "48000", "-b:a", "64k"]
# HDR -> SDR: после уменьшения кадра, иначе 4K считается очень долго
TONE = ("zscale=tin={}:min=bt2020nc:pin=bt2020:t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
        "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p,")
NOISE = ("incomplete frame", "non monotonically increasing dts", "Last message repeated")

def run(*a, text=True):
    return sp.run(a, stdin=sp.DEVNULL, capture_output=True, **(dict(text=True, errors="replace") if text else {}))
def ff(*a):
    r = run("ffmpeg", "-y", "-v", "error", "-nostdin", *map(str, a))
    if r.returncode: raise RuntimeError("ffmpeg: " + r.stderr.strip()[-400:])
    return [x for x in r.stderr.splitlines() if x.strip() and not any(n in x for n in NOISE)]
def probe(f):
    r = run("ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", f)
    if r.returncode: raise RuntimeError("файл не читается")
    return json.loads(r.stdout)
def kind(j, k):
    return [s for s in j["streams"] if s.get("codec_type") == k and not s.get("disposition", {}).get("attached_pic")]
def packets(f, i):
    x = run("ffprobe", "-v", "error", "-select_streams", str(i), "-count_packets", "-show_entries",
            "stream=nb_read_packets", "-of", "csv=p=0", f).stdout.split()
    x = x[0].strip(",") if x else ""
    return int(x) if x.isdigit() else 0
def sign(f):
    s = os.stat(f); return [s.st_size, int(s.st_mtime)]
def thumb(f, i, t, tone=""):
    return run("ffmpeg", "-v", "error", "-nostdin", "-ss", f"{t:.2f}", "-i", f, "-map", f"0:{i}", "-frames:v", "1",
               "-vf", f"scale=160:90,{tone}format=gray", "-f", "rawvideo", "-", text=False).stdout
def same(a, b):
    return 1 - sum(abs(x - y) for x, y in zip(a, b)) / len(a) / 255 if len(a) == len(b) == 14400 else 0

def titles(src, V, D, pre, dst, tone=""):
    """Кадры титров снимаются с исходника: в сжатой копии мелкие фамилии не прочесть."""
    ok = True; X = int(max(0, D - TAIL)); seq = os.path.splitext(src)[1].lower() in (".ts", ".m2ts", ".mpg", ".mpeg")
    for name, start, length in (("open", 0, min(HEAD, D)), ("full", X, D - X)):
        d = f"{dst}/{name}"; shutil.rmtree(d, ignore_errors=True); os.makedirs(d)
        cut = f"trim=start={start}:duration={length},setpts=PTS-STARTPTS," if seq else ""
        ff(*([] if seq else ["-ss", start, "-t", length]), "-i", src, "-map", f"0:{V['index']}",
           "-vf", f"{cut}{pre},fps=1,scale='min(1920,iw)':-2{',' + tone + 'scale=' if tone else ':'}out_range=pc,format=yuvj420p", "-q:v", "3", d + "/n%06d.jpg")
        L = sorted(os.listdir(d))
        for i, f in enumerate(L): os.replace(f"{d}/{f}", f"{d}/{start + i:08.1f}.jpg")
        ok = ok and len(L) >= length * .97 - 3
    return ok

def film(src, out, want_titles):
    t0 = time.time(); n = os.path.splitext(os.path.basename(src))[0]; F = f"{out}/{n}"; report = F + "/проверка.json"; sg = sign(src)
    if os.path.exists(report):
        old = json.load(open(report, encoding="utf-8"))
        if old["исходник"] != src: raise RuntimeError(f"папка «{n}» уже занята другим фильмом: {old['исходник']}")
        if old["подпись"] == sg and old["готово"] and (old["титры"] or not want_titles): return print("  уже готово")
    j = probe(src); VV = kind(j, "video"); A = kind(j, "audio"); S = kind(j, "subtitle"); D = float(j["format"].get("duration", 0))
    if not VV or D <= 0: raise RuntimeError("в файле нет видео")
    V = VV[0]
    hdr = V.get("color_transfer") in ("smpte2084", "arib-std-b67"); tone = TONE.format(V["color_transfer"]) if hdr else ""
    if hdr and " zscale " not in run("ffmpeg", "-hide_banner", "-filters").stdout: raise RuntimeError("это HDR, а в этом ffmpeg нет фильтра zscale")
    if not A: print("  внимание: в исходнике нет звука", flush=True)
    os.makedirs(F, exist_ok=True)
    if shutil.disk_usage(out).free < D * 6e4 + 2e9: raise RuntimeError("мало места на диске")
    pre = ("" if V.get("field_order", "progressive") in ("progressive", "unknown") else "yadif,") + "scale=trunc(iw*sar/2)*2:ih,setsar=1"
    cm = "bt709" if hdr else V.get("color_space"); cm = cm if cm in ("bt709", "smpte170m", "bt470bg") else "bt709" if V["width"] >= 1200 or V["height"] >= 700 else "bt470bg"
    tele = [s for s in S if s["codec_name"] == "dvb_teletext"]; S = [s for s in S if s not in tele]
    tmp, dst = F + "/.часть.mkv", f"{F}/{n}.mkv"
    print("  сжимаю…", flush=True)
    a = ["-i", src, "-map", f"0:{V['index']}"]
    for s in A + S: a += ["-map", f"0:{s['index']}"]
    a += ["-map_metadata", "0", "-map_chapters", "0", "-vf", f"{pre},scale='trunc(min({WIDTH},iw)/2)*2':-2:flags=bicubic,{tone}format=yuv420p",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", CRF, "-fps_mode", "passthrough", "-colorspace", cm, "-color_primaries", cm,
          "-color_trc", "bt709" if cm == "bt709" else "smpte170m", *SOUND, "-c:s", "copy"]
    for i, s in enumerate(S):
        if s["codec_name"] == "mov_text": a += [f"-c:s:{i}", "srt"]
    warn = ff(*a, tmp); os.replace(tmp, dst)
    T = F + "/Дорожки"; side = True
    for s in tele:
        os.makedirs(T, exist_ok=True); ff("-i", src, "-map", f"0:{s['index']}", "-c", "copy", f"{T}/телетекст_{s['index']}.ts")
    for x in sorted(glob.glob(glob.escape(os.path.splitext(src)[0]) + ".*")):
        e = os.path.splitext(x)[1].lower(); y = f"{T}/{os.path.basename(x)}"
        if e in SUBS: os.makedirs(T, exist_ok=True); shutil.copy2(x, y); side = side and os.path.getsize(x) == os.path.getsize(y)
        elif e in AUDIO:
            os.makedirs(T, exist_ok=True); ff("-i", x, "-map", "0:a", *SOUND, y + ".m4a")
            side = side and abs(float(probe(x)["format"].get("duration", 0)) - float(probe(y + ".m4a")["format"]["duration"])) < 2
    if want_titles: print("  снимаю кадры титров…", flush=True); tit = titles(src, V, D, pre, f"{out}/Кадры_титров/{n}", tone)
    print("  проверяю…", flush=True)
    r = probe(dst); full = run("ffmpeg", "-v", "error", "-nostdin", "-i", dst, "-map", "0:v", "-map", "0:a?", "-f", "null", "-")
    p0, p1 = packets(src, V["index"]), packets(dst, 0)
    pics = [same(thumb(src, V["index"], D * k / 13, tone), thumb(dst, 0, D * k / 13)) for k in range(1, 13)]
    C = {"длительность совпала": abs(float(r["format"]["duration"]) - D) < 1.5,
         "все кадры на месте": p1 > 0 and abs(p0 - p1) <= max(3, p0 * .002),
         "копия читается целиком": full.returncode == 0 and not [x for x in full.stderr.splitlines() if x.strip() and not any(z in x for z in NOISE)],
         "звуковые дорожки все": len(kind(r, "audio")) == len(A), "субтитры все": len(kind(r, "subtitle")) == len(S),
         "картинка та же": sum(x > .95 for x in pics) >= 10, "файлы рядом": side,
         "исходник читался без ошибок": not warn, "исходник не менялся": sign(src) == sg}
    if want_titles: C["кадры титров"] = tit
    M = {"исходник": src, "подпись": sg, "готово": all(C.values()), "титры": want_titles, "hdr": hdr, "без_звука": not A, "проверки": C, "кадров": [p0, p1],
         "картинка": [round(x, 3) for x in pics], "жалобы": warn[:20], "было_МБ": round(sg[0] / 1e6), "стало_МБ": round(os.path.getsize(dst) / 1e6)}
    json.dump(M, open(report, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if not M["готово"]: raise RuntimeError("не прошло: " + ", ".join(k for k, v in C.items() if not v))
    print(f"  готово: {M['было_МБ']} -> {M['стало_МБ']} МБ за {(time.time() - t0) / 60:.1f} мин")

def main():
    a = [x for x in sys.argv[1:] if x != "--без-титров"]; want = "--без-титров" not in sys.argv
    if len(a) < 2 or a[0].startswith("-"): sys.exit(__doc__)
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")): sys.exit("Нужен ffmpeg: brew install ffmpeg")
    out = os.path.abspath(a[0]); L = []; bad = []
    for x in map(os.path.abspath, a[1:]):
        if os.path.isfile(x): L.append(x); continue
        if not os.path.isdir(x): sys.exit(f"Не найдено: {x}")
        for d, dirs, fs in os.walk(x):
            dirs[:] = sorted(q for q in dirs if not q.startswith(".") and os.path.join(d, q) != out)
            L += [os.path.join(d, f) for f in sorted(fs) if os.path.splitext(f)[1].lower() in VIDEO and not f.startswith(".")]
    for i, f in enumerate(L, 1):
        print(f"[{i}/{len(L)}] {os.path.basename(f)}", flush=True)
        try: film(f, out, want)
        except Exception as e: bad.append(f); print("  ОШИБКА:", e)
    print(f"\nИтого: {len(L)}, с ошибками: {len(bad)}"); [print("  ", f) for f in bad]; sys.exit(bool(bad))
main()
