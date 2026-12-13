"""Gira DENTRO la VM Colab: prepara llama.cpp CUDA ed Elephant-1 Q8_0 decisionale, avvia llama-server su loopback.

Variabili: `MAX_MIN` (durata prevista della finestra; il guardiano rilascia la VM dopo `MAX_MIN + 15` minuti),
`LLAMA_TAG`, `ELEPHANT_QUANT`, `CTX`, `SLOTS`. Lo stato si legge dai file: `PRONTO` a server pronto, `ERRORE`
se l'avvio fallisce (l'esito di `colab exec` non è affidabile). La cache su Drive si usa solo se l'host l'ha
montata prima (`timeout 60 colab drivemount`).
"""
import glob, os, subprocess, sys, tarfile, threading, time, urllib.request

LLAMA_TAG = os.environ.get("LLAMA_TAG", "b13171")
QUANT = os.environ.get("ELEPHANT_QUANT", "Q8_0")
MAX_MIN = float(os.environ.get("MAX_MIN", "60"))
BASE = "/content/elephant"
PORT = 8999
os.makedirs(BASE, exist_ok=True)
t0 = time.time()


def passo(msg):
    riga = f"[{time.time() - t0:6.1f}s] {msg}"
    print(riga, flush=True)
    with open(f"{BASE}/avvio.log", "a") as f:
        f.write(riga + "\n")


def sh(cmd):
    subprocess.run(cmd, shell=True, check=True)


def guardiano(minuti):
    """Rilascia la VM dopo `minuti`: strato di spegnimento che non dipende dall'host."""
    def corpo():
        time.sleep(minuti * 60)
        open(f"{BASE}/GUARDIANO", "w").write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        from google.colab import runtime
        runtime.unassign()
    threading.Thread(target=corpo, daemon=True, name=f"guardiano-{minuti}").start()
    passo(f"guardiano: rilascio della VM fra {minuti:g} min")


def innesta(src_path, tmpl_path, out_path):
    """Metadati decisionali e attenzione non causale in una sola riscrittura (stesso esito dei due script
    `graft_decision_metadata.py` e `graft_noncausal.py` di waseigo/elephant-1-decision-GGUF)."""
    import gguf
    from gguf import GGUFValueType
    salta = {"GGUF.version", "GGUF.tensor_count", "GGUF.kv_count", "general.architecture"}
    src = gguf.GGUFReader(src_path)
    w = gguf.GGUFWriter(out_path, "qwen35")
    for key, field in src.fields.items():
        if key not in salta:
            w.add_key_value(key, field.contents(), field.types[0], field.types[1] if len(field.types) > 1 else None)
    w.add_chat_template([{"name": "systemone", "template": open(tmpl_path, encoding="utf-8").read()}])
    w.add_key_value("qwen35.decision.type", "openjev", GGUFValueType.STRING)
    for qtype in ("choice", "score", "noul"):
        w.add_key_value(f"qwen35.decision.temperature.{qtype}", 1.0, GGUFValueType.FLOAT32)
    w.add_key_value("qwen35.attention.causal", False, GGUFValueType.BOOL)
    for t in src.tensors:
        w.add_tensor(t.name, t.data, raw_shape=t.data.shape, raw_dtype=t.tensor_type)
    w.write_header_to_file()
    w.write_kv_data_to_file()
    w.write_tensors_to_file()
    w.close()


def avvia():
    # 1. binari llama.cpp CUDA 12.8 + runtime cudart
    bindir = f"{BASE}/llama-{LLAMA_TAG}"
    if not os.path.exists(f"{bindir}/.pronto"):
        os.makedirs(bindir, exist_ok=True)
        for nome in (f"llama-{LLAMA_TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz", f"cudart-llama-{LLAMA_TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz"):
            dest = f"{BASE}/{nome}"
            urllib.request.urlretrieve(f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_TAG}/{nome}", dest)
            with tarfile.open(dest) as t:
                t.extractall(bindir)
        open(f"{bindir}/.pronto", "w").close()
    server = glob.glob(f"{bindir}/**/llama-server", recursive=True)[0]
    libdir = os.path.dirname(server)
    cudart = sorted({os.path.dirname(p) for p in glob.glob(f"{bindir}/**/libcudart*", recursive=True)})
    passo(f"llama.cpp {LLAMA_TAG}: {server}")

    # 2. pesi decisionali: cache su Drive se montata, altrimenti Hugging Face e una riscrittura dei metadati
    sh("pip install -q 'gguf>=0.19' 2>&1 | tail -1")
    finale = f"{BASE}/elephant-1-{QUANT}-decision.gguf"
    cache = f"/content/drive/MyDrive/colab-elephant/elephant-1-{QUANT}-decision.gguf"
    if not os.path.exists(finale) and os.path.exists(cache):
        sh(f"cp {cache} {finale}.parz && mv {finale}.parz {finale}")
        passo("modello copiato dalla cache su Drive")
    if not os.path.exists(finale):
        from huggingface_hub import hf_hub_download  # preinstallato su Colab
        os.environ.setdefault("HF_XET_HIGH_PERFORMANCE", "1")
        src = hf_hub_download("mradermacher/elephant-1-GGUF", f"elephant-1.{QUANT}.gguf", local_dir=BASE)
        passo(f"scaricato {src} ({os.path.getsize(src) / 1e9:.2f} GB)")
        tmpl = hf_hub_download("waseigo/elephant-1-decision-GGUF", "systemone.jinja", local_dir=BASE)
        innesta(src, tmpl, f"{finale}.parz")
        os.rename(f"{finale}.parz", finale)
        os.remove(src)
        passo("metadati decisionali applicati (una riscrittura)")

    # 3. llama-server su loopback della VM (mai esposto)
    env = dict(os.environ, LD_LIBRARY_PATH=":".join([libdir, *cudart, os.environ.get("LD_LIBRARY_PATH", "")]))
    log = open(f"{BASE}/server.log", "w")
    subprocess.Popen([server, "-m", finale, "-ngl", "99", "-c", os.environ.get("CTX", "16384"),
                      "-np", os.environ.get("SLOTS", "4"), "-fa", "on", "--jinja", "--cache-ram", "0",
                      "--host", "127.0.0.1", "--port", str(PORT)],
                     stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
    for _ in range(600):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
                if r.status == 200:
                    break
        except Exception:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("llama-server non pronto:\n" + open(f"{BASE}/server.log").read()[-3000:])
    passo("llama-server pronto")
    open(f"{BASE}/PRONTO", "w").write(f"{time.time() - t0:.0f}\n")


guardiano(MAX_MIN + 15)
try:
    avvia()
except Exception as exc:
    open(f"{BASE}/ERRORE", "w").write(f"{type(exc).__name__}: {exc}\n")
    raise
