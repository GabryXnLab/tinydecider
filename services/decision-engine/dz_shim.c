// Superficie C minima sopra libllama per lo scoring decisionale: caricamento, tokenizzazione,
// decode multi-sequenza con logit letti solo alle posizioni richieste e ristretti ai token-opzione,
// fork/snapshot dello stato di sequenza (KV attention + stati ricorrenti Gated DeltaNet).
// Derivato da code/dz_shim.c di cosetoenor/decider-2b-GGUF (Apache-2.0).
#include "llama.h"
#include <stdint.h>
#include <stdlib.h>

typedef struct {
    struct llama_model *m;
    struct llama_context *c;
    const struct llama_vocab *v;
    int n_batch;
} dz_t;

void *dz_load(const char *path, int n_threads, int n_ctx, int n_batch, int n_seq_max, int use_mmap) {
    llama_backend_init();
    struct llama_model_params mp = llama_model_default_params();
    mp.n_gpu_layers = 0;
    // Senza mmap i pesi Q8_0 vengono caricati direttamente nel layout "repacked" per i kernel
    // dotprod di ARM, senza una seconda copia mappata accanto.
    mp.load_mode = use_mmap ? LLAMA_LOAD_MODE_MMAP : LLAMA_LOAD_MODE_NONE;
    struct llama_model *m = llama_model_load_from_file(path, mp);
    if (!m) return NULL;
    struct llama_context_params cp = llama_context_default_params();
    cp.n_ctx = n_ctx;
    cp.n_batch = n_batch;
    cp.n_ubatch = n_batch;
    cp.n_seq_max = n_seq_max;
    // Buffer KV unificato: le sequenze forkate condividono le celle del prefisso comune.
    cp.kv_unified = true;
    cp.n_threads = n_threads;
    cp.n_threads_batch = n_threads;
    cp.no_perf = true;
    struct llama_context *c = llama_init_from_model(m, cp);
    if (!c) return NULL;
    dz_t *h = calloc(1, sizeof *h);
    h->m = m;
    h->c = c;
    h->v = llama_model_get_vocab(m);
    h->n_batch = n_batch;
    return h;
}

int dz_n_ctx(void *hp) { return (int)llama_n_ctx(((dz_t *)hp)->c); }

// Tokenizza senza BOS e senza interpretare i token speciali. Ritorna il numero di token
// (negativo = buffer insufficiente, con il numero richiesto cambiato di segno).
int dz_tokenize(void *hp, const char *text, int len, int32_t *out, int cap) {
    dz_t *h = hp;
    return llama_tokenize(h->v, text, len, out, cap, false, false);
}

void dz_clear(void *hp) {
    dz_t *h = hp;
    llama_memory_clear(llama_get_memory(h->c), true);
}

void dz_seq_cp(void *hp, int src, int dst) {
    dz_t *h = hp;
    llama_memory_seq_cp(llama_get_memory(h->c), src, dst, -1, -1);
}

void dz_seq_rm(void *hp, int seq) {
    dz_t *h = hp;
    llama_memory_seq_rm(llama_get_memory(h->c), seq, -1, -1);
}

// Decodifica n token (token, posizione, sequenza) a blocchi di n_batch.
// want: indici (crescenti, relativi a toks) di cui servono i logit.
// out[k * n_ids + j] = logit del token ids[j] alla posizione want[k]. Ritorna 0 se ok.
int dz_decode(void *hp, const int32_t *toks, const int32_t *pos, const int32_t *seq, int n,
              const int32_t *want, int n_want, const int32_t *ids, int n_ids, float *out) {
    dz_t *h = hp;
    int k = 0;
    struct llama_batch b = llama_batch_init(h->n_batch, 0, 1);
    for (int start = 0; start < n; start += h->n_batch) {
        int len = n - start < h->n_batch ? n - start : h->n_batch;
        for (int i = 0; i < len; i++) {
            b.token[i] = toks[start + i];
            b.pos[i] = pos[start + i];
            b.n_seq_id[i] = 1;
            b.seq_id[i][0] = seq[start + i];
            b.logits[i] = 0;
        }
        int k0 = k;
        while (k < n_want && want[k] < start + len) b.logits[want[k++] - start] = 1;
        b.n_tokens = len;
        int rc = llama_decode(h->c, b);
        if (rc != 0) {
            llama_batch_free(b);
            return rc;
        }
        for (int q = k0; q < k; q++) {
            const float *lg = llama_get_logits_ith(h->c, want[q] - start);
            for (int j = 0; j < n_ids; j++) out[q * n_ids + j] = lg[ids[j]];
        }
    }
    llama_batch_free(b);
    return 0;
}

size_t dz_state_size(void *hp, int seq) { return llama_state_seq_get_size(((dz_t *)hp)->c, seq); }
size_t dz_state_get(void *hp, int seq, uint8_t *buf, size_t n) { return llama_state_seq_get_data(((dz_t *)hp)->c, buf, n, seq); }
size_t dz_state_set(void *hp, int seq, const uint8_t *buf, size_t n) { return llama_state_seq_set_data(((dz_t *)hp)->c, buf, n, seq); }
