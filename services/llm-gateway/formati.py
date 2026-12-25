"""Ciò che distingue i quattro formati (PROGETTO §Contratto): rotta verso il provider, intestazione della chiave del
provider, modifiche ammesse al corpo, lettura di usage (JSON e SSE), forma degli errori del gateway.

Un formato nuovo o una differenza nuova fra formati si aggiunge qui; inoltro.py e gateway.py non conoscono i formati.
"""
import json

FORMATI = ("openai", "anthropic", "gemini", "systemone")
STATI_GEMINI = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
                429: "RESOURCE_EXHAUSTED", 502: "UNAVAILABLE", 504: "DEADLINE_EXCEEDED"}


def errore(formato, tipo, stato, messaggio):
    """Corpo d'errore del gateway nella forma del formato; il messaggio è testo del gateway, mai di un provider."""
    if formato == "anthropic":
        return {"type": "error", "error": {"type": tipo, "message": messaggio}}
    if formato == "gemini":
        return {"error": {"code": stato, "message": f"{tipo}: {messaggio}", "status": STATI_GEMINI.get(stato, "UNKNOWN"),
                          "reason": tipo}}
    if formato == "systemone":
        return {"error": f"{tipo}: {messaggio}", "type": tipo}
    return {"error": {"message": messaggio, "type": tipo, "code": tipo}}   # openai e GET /v1/models


def url_provider(formato, base, modello, metodo=None):
    if formato == "openai":
        return f"{base}/chat/completions"
    if formato == "anthropic":
        return f"{base}/v1/messages"
    if formato == "gemini":
        return f"{base}/v1beta/models/{modello}:{metodo}"
    return f"{base}/v1/systemone"


def intestazione_chiave(formato, chiave):
    if formato == "anthropic":
        return {"x-api-key": chiave}
    if formato == "gemini":
        return {"x-goog-api-key": chiave}
    return {"authorization": f"Bearer {chiave}"}


def _dumps(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def corpo_provider(formato, grezzo, obj, modello):
    """Corpo da inoltrare e se togliere il pezzo SSE di solo usage. Si cambia solo model (non in gemini, dove il modello
    sta nel percorso) e, in openai con stream, stream_options.include_usage. Restituisce (bytes, togli_pezzo_usage)."""
    if formato == "gemini":
        return grezzo, False
    obj = dict(obj, model=modello)   # copia: la stessa richiesta può ripartire verso un altro elemento della catena
    togli = False
    if formato == "openai" and obj.get("stream") is True:
        so = obj.get("stream_options")
        if not (isinstance(so, dict) and so.get("include_usage")):
            obj["stream_options"] = dict(so if isinstance(so, dict) else {}, include_usage=True)
            togli = True
    return _dumps(obj), togli


def pezzo_da_togliere(formato, obj, togli):
    """In openai SSE, se il chiamante non aveva chiesto include_usage, si toglie solo il pezzo con choices vuoto;
    un usage dentro un pezzo con contenuto (DeepSeek) passa (scostamento 2)."""
    return togli and formato == "openai" and isinstance(obj, dict) and obj.get("choices") == []


def _n(d, *chiavi):
    for k in chiavi:
        d = d.get(k) if isinstance(d, dict) else None
    return d if isinstance(d, (int, float)) else 0


USCITA_PRESUNTA = 4096   # il chiamante non ha posto un tetto: serve comunque una cifra da prenotare sul budget
USCITA_MAX = 1_000_000


def max_uscita(formato, obj):
    """Token di uscita da presumere prima della risposta: il tetto chiesto dal chiamante, se c'è."""
    if formato == "systemone":
        return 0
    if formato == "gemini":
        v = _n(obj, "generationConfig", "maxOutputTokens")
    else:
        v = _n(obj, "max_completion_tokens") or _n(obj, "max_tokens")
    return int(min(v, USCITA_MAX)) if v > 0 else USCITA_PRESUNTA


def usage_openai(u):
    cache = _n(u, "prompt_cache_hit_tokens") or _n(u, "prompt_tokens_details", "cached_tokens")
    return (_n(u, "prompt_tokens") - cache, cache, _n(u, "completion_tokens"))


def usage_anthropic(u):
    return (_n(u, "input_tokens") + _n(u, "cache_creation_input_tokens"), _n(u, "cache_read_input_tokens"),
            _n(u, "output_tokens"))


def usage_gemini(u):
    cache = _n(u, "cachedContentTokenCount")
    return (_n(u, "promptTokenCount") - cache, cache, _n(u, "candidatesTokenCount") + _n(u, "thoughtsTokenCount"))


def usage_systemone(u):
    return (_n(u, "input_tokens"), _n(u, "cached_tokens"), _n(u, "output_tokens"))


def usage_json(formato, obj):
    """(token_in, token_cache, token_out) da una risposta JSON, None se manca."""
    if not isinstance(obj, dict):
        return None
    if formato == "gemini":
        return usage_gemini(obj["usageMetadata"]) if isinstance(obj.get("usageMetadata"), dict) else None
    u = obj.get("usage")
    if not isinstance(u, dict):
        return None
    return {"openai": usage_openai, "anthropic": usage_anthropic, "systemone": usage_systemone}[formato](u)


def usage_evento(formato, obj, prec):
    """Aggiorna l'usage visto finora con un evento SSE (oggetto JSON già decodificato); restituisce il nuovo valore."""
    if not isinstance(obj, dict):
        return prec
    if formato == "openai":
        return usage_openai(obj["usage"]) if isinstance(obj.get("usage"), dict) else prec
    if formato == "gemini":
        return usage_gemini(obj["usageMetadata"]) if isinstance(obj.get("usageMetadata"), dict) else prec
    if formato == "anthropic":
        if obj.get("type") == "message_start" and isinstance(obj.get("message", {}).get("usage"), dict):
            return usage_anthropic(obj["message"]["usage"])
        if obj.get("type") == "message_delta" and isinstance(obj.get("usage"), dict):
            tin, tca, _ = prec or (0, 0, 0)
            return (tin, tca, _n(obj["usage"], "output_tokens"))
    return prec
