# 🧠 Korado AI - Podcast Knowledge System

**Production-ready podcast intelligence platform** with speaker diarization, knowledge graph extraction, and advanced RAG (Retrieval-Augmented Generation).

[![Status](https://img.shields.io/badge/status-production--ready-green)]()
[![Python](https://img.shields.io/badge/python-3.11-blue)]()
[![PostgreSQL](https://img.shields.io/badge/postgresql-15%2B-blue)]()
[![License](https://img.shields.io/badge/license-proprietary-red)]()

---

## 🎯 Overview

Korado AI transforms podcast episodes into searchable knowledge by:
- **🎤 Diarizing speakers** using pyannote.audio
- **📝 Transcribing** with Whisper (local or OpenAI)
- **🧠 Extracting Q&A pairs** for Croatian content
- **🕸️ Building knowledge graphs** with entities and relationships
- **🔍 Enabling semantic search** via pgvector
- **💬 Answering questions** using GPT with context

---

## 🚀 Quick Start

### Prerequisites

- Docker & Docker Compose
- 8GB+ RAM
- 50GB+ storage (for audio files)
- **API Keys**:
  - OpenAI API key (`OPENAI_API_KEY`)
  - Hugging Face token (`HF_TOKEN`) for diarization

### Installation

```bash
# 1. Clone repository
git clone <repo-url> korado
cd korado

# 2. Copy environment template
cp .env.example .env

# 3. Edit .env with your API keys
vim .env  # Add OPENAI_API_KEY and HF_TOKEN

# 4. Start services
docker compose up -d --build

# 5. Check status
docker compose ps
```

### Access UI

Open **http://localhost:8000** in your browser

- **Chat**: `/chat.html` - Ask questions about podcast content
- **Ingest**: `/ingest.html` - Upload and process MP3 files
- **Admin**: `/admin.html` - System monitoring and statistics

---

## 📂 Project Structure

```
korado/
├── app/
│   ├── main.py              # FastAPI application
│   ├── database.py          # PostgreSQL + pgvector
│   ├── ingest.py            # Audio processing pipeline
│   ├── diarize.py           # Speaker diarization
│   ├── qa_extract.py        # Q&A extraction (Croatian)
│   ├── knowledge_graph.py   # Entity extraction & KG
│   ├── rag.py               # RAG query engine
│   ├── worker.py            # Background jobs (RQ)
│   └── static/              # Web UI (Tailwind CSS)
├── docker-compose.yml       # Service orchestration
├── Dockerfile               # Application container
├── init.sql                 # Database schema
├── requirements.txt         # Python dependencies
├── Makefile                 # Common commands
├── ARCHITECTURE.md          # Detailed documentation
└── README.md                # This file
```

---

## 🎬 Usage

### 1. Ingest Podcast Episodes

**Option A**: Web UI

1. Navigate to http://localhost:8000/ingest.html
2. Upload MP3 files
3. Click "Ingest All" or individual file buttons
4. Monitor progress in real-time

**Option B**: Manual file placement

```bash
# Copy MP3s to data directory
cp *.mp3 data/audio/

# Trigger ingestion via API
curl -X POST http://localhost:8000/ingest \
  -H "Content-Type: application/json" \
  -d '{"process_all": true}'
```

### 2. Chat Interface

Navigate to http://localhost:8000/chat.html

Example questions:
- "Što je Korado rekao o umjetnoj inteligenciji?"
- "Koji gosti su govorili o tehnologiji?"
- "Kako funkcionira machine learning?"

### 3. Knowledge Graph Exploration

```bash
# Search entities
curl "http://localhost:8000/kg/entities/search?q=AI"

# Get entity details
curl "http://localhost:8000/kg/entities/1"

# Get episode entities
curl "http://localhost:8000/kg/episode/1/entities"

# Get co-occurrence network
curl "http://localhost:8000/kg/graph/cooccurrences?min_count=3"
```

---

## ⚙️ Configuration

### Environment Variables

Key settings in `.env`:

```bash
# Required
OPENAI_API_KEY=sk-...
HF_TOKEN=hf_...

# Performance
WHISPER_MODEL=large-v2          # tiny|base|small|medium|large-v2
WHISPER_DEVICE=cpu              # cpu|cuda|auto
USE_OPENAI_WHISPER=false        # Use API instead of local

# Diarization
ENABLE_DIARIZATION=true
GUEST_NAME=Guest

# RAG
TOP_K=5
MAX_CONTEXT_CHARS=4000
ENABLE_MULTI_QUERY=true
```

See [`.env.production`](.env.production) for full configuration.

---

## 🏗️ Architecture

### System Components

```
┌─────────────┐
│   Client    │  → Tailwind CSS + Vanilla JS
└──────┬──────┘
       │
┌──────▼──────┐
│  FastAPI    │  → Python 3.11 + Uvicorn
└──────┬──────┘
       │
   ┌───┴────┬──────────┬────────┐
   │        │          │        │
┌──▼──┐ ┌──▼──┐ ┌─────▼──┐ ┌──▼──────┐
│ PG  │ │Redis│ │RQ Worker│ │Prom/Graf│
│+vec │ │Queue│ │Background│ │Monitor  │
└─────┘ └─────┘ └─────────┘ └─────────┘
```

### Ingestion Pipeline

```
MP3 → Diarize → Transcribe → Filter Speaker → 
Extract Q&A → Extract Entities → Build KG → 
Generate Embeddings → Store in PostgreSQL
```

### Query Pipeline

```
Question → Multi-Query Rewrite → 
[Vector Search + KG Traversal] → 
MMR Re-ranking → LLM Generation → 
Answer + Sources
```

---

## 🔧 Development

### Run tests

```bash
docker compose exec web pytest tests/ -v
```

### Access database

```bash
# PostgreSQL shell
docker compose exec postgres psql -U korado -d korado

# Check tables
\dt

# Query episodes
SELECT id, title, status FROM episodes LIMIT 5;
```

### View logs

```bash
# All services
docker compose logs -f

# Web only
docker compose logs -f web

# Worker only
docker compose logs -f worker
```

### Make commands

```bash
make help        # Show all commands
make build       # Build images
make up          # Start services
make down        # Stop services
make logs        # Follow logs
make shell       # Open container shell
make db-backup   # Backup database
make status      # Check health
```

---

## 📊 Monitoring

### Dashboards

- **Grafana**: http://localhost:3000 (admin/admin)
- **Prometheus**: http://localhost:9090

### Metrics

- Request rate, latency, error rate
- Ingestion pipeline duration
- Vector search performance
- Database connection pool usage

---

## 🐛 Troubleshooting

### Problem: Diarization fails

**Solution**: Check `HF_TOKEN` is set and you've accepted the pyannote.audio license:
https://huggingface.co/pyannote/speaker-diarization

### Problem: Transcription slow

**Solution**: Use GPU or OpenAI API
```bash
# GPU (if available)
WHISPER_DEVICE=cuda
WHISPER_COMPUTE_TYPE=float16

# Or use OpenAI API
USE_OPENAI_WHISPER=true
```

### Problem: Out of memory

**Solution**: Reduce worker concurrency
```bash
WORKER_CONCURRENCY=1  # In .env
```

### Problem: Database connection errors

**Solution**: Check PostgreSQL is healthy
```bash
docker compose ps postgres
docker compose logs postgres
```

---

## 📈 Performance

### Typical Processing Times (52-min episode)

| Phase | CPU (int8) | GPU (float16) | OpenAI API |
|-------|------------|---------------|------------|
| Diarization | 8-12 min | 2-4 min | N/A |
| Transcription | 45-60 min | 8-15 min | 3-5 min |
| Q&A Extract | 2-3 min | 2-3 min | 2-3 min |
| Entity Extract | 1-2 min | 1-2 min | 1-2 min |
| Embeddings | 1-2 min | <1 min | <1 min |
| **Total** | **60-80 min** | **15-25 min** | **8-12 min** |

### Query Latency

- Vector search: < 100ms
- Knowledge graph: < 200ms
- LLM generation: 2-4 seconds
- **Total**: 2-5 seconds

---

## 🚢 Production Deployment

### 1. Security

```bash
# Generate strong passwords
openssl rand -base64 32

# Update .env
POSTGRES_PASSWORD=<strong-password>
ADMIN_TOKEN=<secure-token>
```

### 2. Backups

```bash
# Automated backups (crontab)
0 2 * * * cd /path/to/korado && make db-backup

# Full backup (DB + files)
tar -czf korado_backup.tar.gz data/ backups/
```

### 3. Reverse Proxy (NGINX)

```nginx
server {
    listen 80;
    server_name korado.example.com;
    
    location / {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

### 4. HTTPS with Let's Encrypt

```bash
certbot --nginx -d korado.example.com
```

---

## 🤝 Contributing

1. Create feature branch: `git checkout -b feature/amazing-feature`
2. Commit changes: `git commit -m 'Add amazing feature'`
3. Push to branch: `git push origin feature/amazing-feature`
4. Open Pull Request

---

## 📄 License

Proprietary - Internal Use Only

---

## 🙏 Acknowledgments

- **pyannote.audio** for speaker diarization
- **Whisper** for transcription
- **pgvector** for vector similarity search
- **FastAPI** for web framework

---

## 📞 Support

For issues and questions:
- Documentation: [`ARCHITECTURE.md`](ARCHITECTURE.md)
- Issue tracker: GitHub Issues
- Email: support@example.com

---

**Built with ❤️ for Croatian podcast knowledge extraction**
