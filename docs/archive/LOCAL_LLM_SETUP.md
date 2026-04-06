# 🤖 Local LLM Setup with Ollama

**Date**: January 7, 2026  
**Status**: ✅ Working  
**Model**: Llama 3.2 3B

---

## Overview

This document describes the setup of a local LLM using Ollama as a free alternative to OpenAI API. This solves API quota/billing issues while providing good Croatian language support for RAG responses.

## Why Local LLM?

### Pros
✅ **Free** - No API costs or quota limits  
✅ **Privacy** - Data stays on your server  
✅ **Offline** - Works without internet  
✅ **Good Croatian support** - Llama 3.2 handles Croatian well  
✅ **Fast enough** - 5-10 seconds per response on CPU  

### Cons
⚠️ **Slower** - 5-10s vs 2-4s with OpenAI  
⚠️ **Lower quality** - ~85-90% of GPT-4 quality  
⚠️ **RAM usage** - ~4GB RAM for 3B model  

## Installation

### 1. Install Ollama

```bash
curl -fsSL https://ollama.com/install.sh | sh
```

This installs:
- Ollama binary to `/usr/local/bin/ollama`
- Systemd service at `/etc/systemd/system/ollama.service`
- Models directory at `/usr/share/ollama/.ollama/models`

### 2. Configure Ollama to Accept Docker Connections

By default, Ollama only listens on `127.0.0.1`. We need it to listen on all interfaces so Docker containers can connect:

```bash
# Create systemd override
sudo mkdir -p /etc/systemd/system/ollama.service.d
sudo tee /etc/systemd/system/ollama.service.d/override.conf > /dev/null <<EOF
[Service]
Environment="OLLAMA_HOST=0.0.0.0:11434"
EOF

# Reload and restart
sudo systemctl daemon-reload
sudo systemctl restart ollama
```

Verify it's listening on all interfaces:
```bash
sudo systemctl status ollama | grep OLLAMA_HOST
# Should show: OLLAMA_HOST:http://0.0.0.0:11434
```

### 3. Download a Model

For Croatian RAG, I recommend **Llama 3.2 3B** (good balance of speed and quality):

```bash
ollama pull llama3.2:3b
```

**Model Options**:
- `llama3.2:3b` - Fast, 4GB RAM, good for RAG (recommended)
- `llama3.1:8b` - Better quality, 8GB RAM, slower
- `mistral:7b` - Alternative, similar to 8B Llama

List available models:
```bash
ollama list
```

### 4. Test Ollama

```bash
# Test API
curl http://localhost:11434/api/tags

# Test Croatian generation
curl http://localhost:11434/api/generate -d '{
  "model": "llama3.2:3b",
  "prompt": "Odgovori na hrvatskom: Što je umjetna inteligencija?",
  "stream": false
}'
```

### 5. Configure Korado to Use Ollama

Edit `.env`:
```bash
# Set LLM backend to ollama
LLM_BACKEND=ollama

# Ollama configuration
OLLAMA_BASE_URL=http://host.docker.internal:11434/v1
OLLAMA_MODEL=llama3.2:3b

# OpenAI as fallback (optional)
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-4o-mini
```

### 6. Update Docker Compose

The `docker-compose.yml` already includes:
- `extra_hosts: - "host.docker.internal:host-gateway"` (allows containers to reach host)
- Environment variables for Ollama configuration

### 7. Restart Services

```bash
docker compose restart web
```

## Usage

### Switch Between LLM Backends

Edit `.env` and change `LLM_BACKEND`:

```bash
# Use local Ollama
LLM_BACKEND=ollama

# Use OpenAI (requires valid API key with credits)
LLM_BACKEND=openai
```

Then restart:
```bash
docker compose restart web
```

### Test Chat

```bash
# Via API
curl -X POST http://localhost:8000/ask \
  -H "Content-Type: application/json" \
  -d '{"question":"O čemu se govori u podcastu?","korado_only":false}'

# Via Web UI
open http://localhost:8000/chat.html
```

## Performance Comparison

| Metric | OpenAI GPT-4 | Ollama Llama 3.2 3B |
|--------|--------------|---------------------|
| Response Quality | 100% (baseline) | ~85-90% |
| Latency | 2-4 seconds | 5-10 seconds |
| Croatian Support | Excellent | Good |
| Cost | $0.01-0.03/query | Free |
| RAM Usage | N/A | ~4GB |
| Requires Internet | Yes | No |

## Troubleshooting

### Error: "Connection error" when calling /ask

**Problem**: Docker container can't reach Ollama on host.

**Solution**: 
1. Check Ollama is running: `sudo systemctl status ollama`
2. Verify it's listening on 0.0.0.0: `sudo systemctl status ollama | grep OLLAMA_HOST`
3. Test from container: `docker compose exec web curl http://host.docker.internal:11434/api/tags`

### Error: "Model not found"

**Problem**: Model not downloaded.

**Solution**:
```bash
ollama pull llama3.2:3b
ollama list  # Verify it's there
```

### Slow responses (>20 seconds)

**Problem**: Model too large for your CPU.

**Solution**: Switch to smaller model:
```bash
ollama pull llama3.2:1b  # Even smaller, faster
```

Then update `.env`:
```bash
OLLAMA_MODEL=llama3.2:1b
```

### Out of memory errors

**Problem**: Not enough RAM for model.

**Solution**:
- Close other applications
- Use smaller model (1B or 3B)
- Switch back to OpenAI API

## Advanced Configuration

### Use GPU Acceleration

If you have an NVIDIA GPU:

1. Install NVIDIA Container Toolkit
2. Ollama will automatically use GPU
3. Expect 10-20x faster responses

### Run Multiple Models

```bash
# Download multiple models
ollama pull llama3.2:3b
ollama pull mistral:7b

# Switch models in .env
OLLAMA_MODEL=mistral:7b
```

### Custom System Prompts

Edit `app/rag.py`, function `ask()`, around line 330:

```python
system = (
    "Odgovaraj na hrvatskom. "
    "Piši u stilu Korada: smireno, stručno, jasno; "
    "preferiraj sažete praktične korake. "
    # Add your custom instructions here
)
```

## Model Recommendations

### For RAG/Chat (Croatian)
1. **llama3.2:3b** ⭐ (recommended) - Fast, good quality
2. **mistral:7b** - Alternative, slightly better reasoning
3. **llama3.1:8b** - Best quality, slower

### For Very Low RAM (<8GB)
1. **llama3.2:1b** - Minimal, basic responses
2. **tinyllama** - Even smaller but lower quality

### For Best Quality (GPU recommended)
1. **llama3.1:70b** - Near GPT-4 quality
2. **mixtral:8x7b** - Excellent reasoning

## Monitoring

### Check Ollama Logs
```bash
sudo journalctl -u ollama -f
```

### Monitor Resource Usage
```bash
# While generating a response
htop  # Check CPU usage
nvidia-smi  # Check GPU usage (if available)
```

## Upgrading

### Update Ollama
```bash
curl -fsSL https://ollama.com/install.sh | sh
sudo systemctl restart ollama
```

### Update Models
```bash
# Models are automatically updated when you pull
ollama pull llama3.2:3b
```

---

## Summary

✅ **Installation**: 5 minutes  
✅ **Model Download**: 5-10 minutes (2GB)  
✅ **Configuration**: Already done in `.env` and `docker-compose.yml`  
✅ **Quality**: 85-90% of OpenAI for RAG use case  
✅ **Speed**: 5-10 seconds per response on CPU  
✅ **Cost**: Free, no API limits  

**Status**: Production ready for Croatian podcast RAG system.

---

**Last Updated**: January 7, 2026  
**Tested With**: Llama 3.2 3B, 32 QA pairs, Croatian podcasts  
**Author**: Development Team
