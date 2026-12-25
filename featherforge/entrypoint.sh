#!/usr/bin/env bash
set -euo pipefail
export HOME=/tmp UV_CACHE_DIR=/tmp/uv-cache

PACK="${MC_PACK:-project-oneblock}"
PROFILE="${MC_PROFILE:-balanced}"
MIN_RAM="${MC_MIN_RAM:-1G}"
MAX_RAM="${MC_MAX_RAM:-3584M}"
ZLIB_LEVEL="${MC_ZLIB_LEVEL:-6}"
IDLE_DELAY="${MC_IDLE_DELAY:-60}"
ARCHIVE="${MC_ARCHIVE:-/data/downloads/Project-OneBlock-ServerPack-0.1.6.zip}"
SERVER_DIR="/data/server"
TELEMETRY_DIR="/data/telemetry"
JAVA_HOME="${JAVA_HOME:-/opt/java/openjdk}"

mkdir -p "$SERVER_DIR" "$TELEMETRY_DIR" /app/.bench
cd /app

# 1. Prepare modpack & NeoForge install once on persistent SSD (/app/.bench)
if [ ! -f "/app/.bench/installs/${PACK}/install.json" ]; then
  echo "[featherforge] Preparing pack ${PACK}..."
  if [ -f "$ARCHIVE" ]; then
    /app/.venv/bin/server setup --pack "$PACK" --archive "$ARCHIVE" --java-home "$JAVA_HOME" --skip-native
  else
    /app/.venv/bin/server setup --pack "$PACK" --java-home "$JAVA_HOME" --skip-native
  fi
fi

# 2. Install prebuilt Rust .so libs and compile Java adapter JARs against this pack's NeoForge once
REGION_SO="/app/.bench/pumpkin-region-build/target/release/libmcbench_pumpkin_zlib.so"
WORLDGEN_SO="/app/.bench/pumpkin-worldgen-build/target/release/libmcbench_pumpkin_worldgen.so"
REGION_JAR="/app/.bench/pumpkin-region-build/pumpkin-region-0.1.0.jar"
WORLDGEN_JAR="/app/.bench/pumpkin-worldgen-build/pumpkin-worldgen-0.1.0.jar"

mkdir -p "$(dirname "$REGION_SO")" "$(dirname "$WORLDGEN_SO")"
cp -f /opt/featherforge-native/libmcbench_pumpkin_zlib.so "$REGION_SO"
cp -f /opt/featherforge-native/libmcbench_pumpkin_worldgen.so "$WORLDGEN_SO"

if [ ! -f "$REGION_JAR" ] || [ ! -f "$WORLDGEN_JAR" ]; then
  echo "[featherforge] Compiling Java adapter JARs against NeoForge..."
  /app/.venv/bin/python - "$PACK" "$JAVA_HOME" << "PYEOF"
import importlib.util, os, shutil, subprocess, sys, zipfile
from pathlib import Path
from mcbench.packs import PACKS

pack = PACKS[sys.argv[1]]
java = Path(sys.argv[2])
install_dir = Path("/app/.bench/installs") / pack.slug
args_rel = Path(f"libraries/net/neoforged/neoforge/{pack.loader_version}/unix_args.txt")

def load_mod(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

for slug, mod_path, jar_name in (
    ("region", Path("/app/adapters/pumpkin-region/common.py"), "pumpkin-region-0.1.0.jar"),
    ("worldgen", Path("/app/adapters/pumpkin-worldgen/common.py"), "pumpkin-worldgen-0.1.0.jar"),
):
    mod = load_mod(mod_path, f"ff_{slug}")
    mod.ARGS = args_rel
    out_dir = Path(f"/app/.bench/pumpkin-{slug}-build")
    classes = out_dir / "classes"
    if classes.exists():
        shutil.rmtree(classes)
    classes.mkdir(parents=True)
    neoforge = install_dir / args_rel.parent / f"neoforge-{pack.loader_version}-universal.jar"
    with zipfile.ZipFile(neoforge) as zf:
        nested = next(n for n in zf.namelist() if n.startswith("META-INF/jarjar/mixinextras-") and n.endswith(".jar"))
        extras = out_dir / Path(nested).name
        extras.write_bytes(zf.read(nested))
    cp = os.pathsep.join(map(str, [*mod.classpath(install_dir), extras]))
    subprocess.run(
        [java / "bin/javac", "--release", "21", "-proc:none", "-cp", cp, "-d", classes,
         *sorted((mod.HERE / "java").rglob("*.java"))],
        check=True,
    )
    subprocess.run(
        [java / "bin/jar", "--create", "--file", out_dir / jar_name,
         "--date", "2026-01-01T00:00:00Z", "-C", classes, ".", "-C", mod.HERE / "resources", "."],
        check=True,
    )
    print(f"[featherforge] Built {out_dir / jar_name}", flush=True)
PYEOF
fi

# 3. Run fast 0-ULP Rust vs Java noise parity check against this pack's NeoForge install
echo "[featherforge] Verifying native 0-ULP noise parity..."
/app/.venv/bin/python - "$PACK" "$JAVA_HOME" "$WORLDGEN_SO" << "VEOF"
import importlib.util, os, shutil, subprocess, sys, tempfile
from pathlib import Path
from mcbench.packs import PACKS

pack = PACKS[sys.argv[1]]
java = Path(sys.argv[2])
so_path = Path(sys.argv[3])
install_dir = Path("/app/.bench/installs") / pack.slug
spec = importlib.util.spec_from_file_location("wg_common", "/app/adapters/pumpkin-worldgen/common.py")
wg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wg)
wg.ARGS = Path(f"libraries/net/neoforged/neoforge/{pack.loader_version}/unix_args.txt")
classes = Path("/app/.bench/pumpkin-worldgen-build/checks")
if classes.exists():
    shutil.rmtree(classes)
classes.mkdir(parents=True)
cp = os.pathsep.join(map(str, [Path("/app/.bench/pumpkin-worldgen-build/pumpkin-worldgen-0.1.0.jar"), *wg.classpath(install_dir)]))
subprocess.run([java / "bin/javac", "--release", "21", "-proc:none", "-cp", cp, "-d", classes,
                Path("/app/adapters/pumpkin-worldgen/checks/WorldgenParityChecks.java")], check=True)
with tempfile.TemporaryDirectory() as tmp:
    subprocess.run([java / "bin/java", "-Dmcbench.worldgen.enabled=true", f"-Dmcbench.worldgen.library={so_path}",
                    "-cp", os.pathsep.join([str(classes), cp]), "dev.mcbench.worldgen.WorldgenParityChecks", "noise"],
                   cwd=tmp, check=True)
VEOF

# 4. Start lightweight background telemetry sampler (RSS + CPU every 5s -> /data/telemetry/resources.csv)
STAMP="$(date +%Y%m%dT%H%M%S)"
GC_LOG="${TELEMETRY_DIR}/gc-${STAMP}.log"
TICKS_CSV="${TELEMETRY_DIR}/ticks-${STAMP}.csv"
RES_CSV="${TELEMETRY_DIR}/resources-${STAMP}.csv"
ln -sfn "$(basename "$GC_LOG")" "${TELEMETRY_DIR}/gc-latest.log"
ln -sfn "$(basename "$TICKS_CSV")" "${TELEMETRY_DIR}/ticks-latest.csv"
ln -sfn "$(basename "$RES_CSV")" "${TELEMETRY_DIR}/resources-latest.csv"

/app/.venv/bin/python - "$$" "$RES_CSV" << "PYEOF" &
import csv, os, sys, time, psutil
pid = int(sys.argv[1])
out = sys.argv[2]
with open(out, "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["epoch_ns", "rss_mib", "vms_mib", "cpu_s", "host_avail_mib", "swap_used_mib"])
    f.flush()
    while True:
        try:
            p = psutil.Process(pid)
            mi = p.memory_info()
            ct = p.cpu_times()
            vm = psutil.virtual_memory()
            sw = psutil.swap_memory()
            w.writerow([
                time.time_ns(),
                round(mi.rss / 1048576, 2),
                round(mi.vms / 1048576, 2),
                round(ct.user + ct.system, 3),
                round(vm.available / 1048576, 1),
                round(sw.used / 1048576, 1),
            ])
            f.flush()
        except psutil.NoSuchProcess:
            break
        except Exception:
            pass
        time.sleep(5)
PYEOF

EXTRA_ARGS=(
  --pack "$PACK"
  --dir "$SERVER_DIR"
  --profile "$PROFILE"
  --min-ram "$MIN_RAM"
  --max-ram "$MAX_RAM"
  --port 25565
  --native both
  --zlib-level "$ZLIB_LEVEL"
  --idle-delay "$IDLE_DELAY"
  --java-home "$JAVA_HOME"
  --accept-eula
  --extra-jvm-arg="-Xlog:gc*:file=${GC_LOG}:utctime,uptime,level,tags"
  --extra-jvm-arg="--add-exports=java.base/jdk.internal.org.objectweb.asm=ALL-UNNAMED"
  --extra-jvm-arg="-Dmcbench.ticks=${TICKS_CSV}"
  --extra-jvm-arg="-javaagent:/opt/featherforge-native/observer/agent.jar=/opt/featherforge-native/observer/bridge.jar"
)

if [ "${MC_ZGC:-false}" = "true" ]; then
  EXTRA_ARGS+=(--zgc)
fi
if [ "${MC_PARALLEL_FEATURES:-false}" = "true" ]; then
  EXTRA_ARGS+=(--parallel-features)
fi

echo "[featherforge] Launching ${PACK} (${MIN_RAM}..${MAX_RAM}, telemetry -> ${TELEMETRY_DIR})..."
exec /app/.venv/bin/server start "${EXTRA_ARGS[@]}"
