# Motore decisionale nativo: libllama compilata per questa CPU + shim C + server FastAPI.
# Stesso commit di llama.cpp dell'immagine llama-swap in uso (build 11096), così i due percorsi
# (nativo e fallback via llama-swap) usano lo stesso motore.
FROM python:3.12-slim-bookworm AS build
ARG LLAMA_CPP_COMMIT=c550d2f60bde72df19fcef1fef627895095b8ba8
# GGML_NATIVE=ON = -mcpu=native: l'immagine va costruita sulla macchina che la esegue
# (Neoverse-N1: dotprod sì, i8mm/bf16 no).
ARG GGML_NATIVE=ON
ARG BUILD_JOBS=3
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN git init -q llama.cpp && cd llama.cpp \
    && git fetch -q --depth 1 https://github.com/ggml-org/llama.cpp "$LLAMA_CPP_COMMIT" \
    && git checkout -q FETCH_HEAD
RUN cmake -S llama.cpp -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=ON \
        -DGGML_NATIVE=$GGML_NATIVE -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_APP=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
        -DLLAMA_BUILD_TOOLS=OFF -DLLAMA_BUILD_SERVER=OFF -DLLAMA_BUILD_COMMON=OFF \
    && cmake --build build -j"$BUILD_JOBS" --target llama
COPY dz_shim.c .
RUN mkdir -p /opt/decider/lib \
    && cp -a build/bin/*.so* /opt/decider/lib/ \
    && gcc -O2 -shared -fPIC -o /opt/decider/libdz.so dz_shim.c -Illama.cpp/include -Illama.cpp/ggml/include \
        -L/opt/decider/lib -lllama -Wl,-rpath,/opt/decider/lib

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 curl && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    LD_LIBRARY_PATH=/opt/decider/lib
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=build /opt/decider /opt/decider
COPY engine.py .
EXPOSE 8080
# Un solo worker: il modello e il contesto llama sono per processo.
CMD ["uvicorn", "engine:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
