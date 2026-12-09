#!/usr/bin/env bash
# The spike's steps, each timed. A step that fails is noted and the next ones still run where they can: the point is to learn.
set -u
OUT="$PWD/out"
mkdir -p "$OUT"
T0=$(date +%s)
t() { local name="$1"; shift; local s=$(date +%s); "$@" > "$OUT/$name.log" 2>&1; local rc=$?; echo "$name: $(( $(date +%s) - s )) s (rc $rc)" | tee -a "$OUT/timings.txt"; return $rc; }

flutter --version | head -2 | tee -a out/timings.txt

# 1. a project the way ours are: pubspec.yaml + lib/ only, the ios/ folder made here
mkdir -p app/lib && cp sample/pubspec.yaml app/ && cp sample/main.dart app/lib/
(cd app && t create flutter create --platforms ios --project-name explore_check --org dev.tapnova.check .)
(cd app && t pub_get flutter pub get)
(cd app && t build flutter build ios --simulator --debug)
APP=$(find app/build/ios/iphonesimulator -maxdepth 1 -name "*.app" | head -1)
echo "app bundle: ${APP:-none} $(du -sh "$APP" 2>/dev/null | cut -f1)" | tee -a out/timings.txt

# 2. a simulator: the newest iPhone the image has
UDID=$(xcrun simctl list devices available -j | python3 -c 'import json,sys
d=json.load(sys.stdin)["devices"]
c=[(k,x) for k,v in d.items() if "iOS" in k for x in v if x["name"].startswith("iPhone")]
c.sort(key=lambda kx:(kx[0],kx[1]["name"]))
print(c[-1][1]["udid"] if c else "")')
echo "simulator: $UDID" | tee -a out/timings.txt
t boot xcrun simctl bootstatus "$UDID" -b
# the persona's settings, before the app starts
t set_dark xcrun simctl ui "$UDID" appearance dark
t set_text xcrun simctl ui "$UDID" content_size extra-extra-extra-large
t install xcrun simctl install "$UDID" "$APP"
BID=$(/usr/libexec/PlistBuddy -c "Print :CFBundleIdentifier" "$APP/Info.plist" 2>/dev/null)
echo "bundle id: $BID" | tee -a out/timings.txt
t launch xcrun simctl launch "$UDID" "$BID" -AppleLanguages "(ar)" -AppleLocale ar_KW
sleep 8
t shot1 xcrun simctl io "$UDID" screenshot out/1-opened.png

# 3. reading and tapping by name: AXe (https://github.com/cameroncooke/AXe)
t axe_install brew install cameroncooke/axe/axe
axe --help > out/axe-help.txt 2>&1
t axe_describe axe describe-ui --udid "$UDID"
cp out/axe_describe.log out/ui-tree.json
python3 - <<'PY' | tee -a out/timings.txt
import json,re
raw=open("out/ui-tree.json").read()
print("ui tree bytes:", len(raw))
for want in ["Add", "Count: 0", "lang=", "tiny"]:
    print(f'  tree has "{want}":', want in raw)
m=re.search(r"lang=\w+ mode=\w+ dir=\w+", raw)
print("  app says:", m.group(0) if m else "(not found)")
labels=[]
def walk(n):
    if isinstance(n,list):
        for x in n: walk(x)
    elif isinstance(n,dict):
        l=n.get("AXLabel")
        if l and l not in labels: labels.append(l)
        walk(n.get("children") or [])
try: walk(json.loads(raw))
except Exception as e: print("  tree is not JSON:", e)
print("  labels:", labels[:40])
PY
# a video of the taps, the way a report would carry it
xcrun simctl io "$UDID" recordVideo --codec h264 --force out/run.mp4 > out/video.log 2>&1 &
VP=$!
sleep 3
t axe_tap axe tap --label "Add" --udid "$UDID" || t axe_tap_id axe tap --id "addButton" --udid "$UDID"
sleep 2
t shot2 xcrun simctl io "$UDID" screenshot out/2-after-tap.png
t axe_describe2 axe describe-ui --udid "$UDID"
grep -o "Count: [0-9]*" out/axe_describe2.log | head -1 | sed 's/^/after the tap: /' | tee -a out/timings.txt
t axe_type axe type "hello" --udid "$UDID"
sleep 2
kill -INT $VP 2>/dev/null; wait $VP 2>/dev/null
echo "video: $(du -h out/run.mp4 2>/dev/null | cut -f1)" | tee -a out/timings.txt
tail -30 out/build.log > out/build-tail.txt 2>/dev/null
echo "total: $(( $(date +%s) - T0 )) s" | tee -a out/timings.txt
exit 0
