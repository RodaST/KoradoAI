# 🔍 Korado AI - Complete Endpoint Reference

## 📊 Main Application URLs

### User Interface
```
🏠 Main Entry Point
http://localhost:8000/
↳ Redirects to chat.html

💬 Chat Interface
http://localhost:8000/chat.html
↳ ChatGPT-style Q&A interface

📤 Ingest Management
http://localhost:8000/ingest.html
↳ File upload and batch processing

👨‍💼 Admin Dashboard
http://localhost:8000/admin.html
↳ System statistics and episode listing
```

---

## 🔧 System Health & Monitoring

### Health Check
```
✅ Basic Health
http://localhost:8000/health
Response: {"status": "ok"}

📊 Database Health
http://localhost:8000/admin/database/health
Response: {
  "status": "healthy",
  "episodes": 0,
  "segments": 0,
  "qa_pairs": 0,
  "database_size_mb": 10.08
}
```

### Prometheus Metrics
```
📈 Application Metrics
http://localhost:8000/metrics
↳ Prometheus-format metrics
↳ Request counts, latencies, errors
↳ Custom application metrics

Metrics Available:
- http_requests_total (by method, endpoint, status)
- http_request_latency_seconds (histograms)
- python_gc_objects_collected_total
- process_cpu_seconds_total
- process_resident_memory_bytes
```

---

## 🎬 Monitoring Dashboards

### Prometheus
```
📈 Prometheus UI
http://localhost:9090

Useful Queries:
- rate(http_requests_total[5m])
- histogram_quantile(0.95, http_request_latency_seconds)
- up{job="fastapi"}

Pages:
http://localhost:9090/graph        # Query interface
http://localhost:9090/targets      # Target health
http://localhost:9090/alerts       # Alert rules
http://localhost:9090/config       # Configuration
http://localhost:9090/rules        # Recording rules
```

### Grafana
```
📊 Grafana Dashboard
http://localhost:3000

Login:
- Username: admin
- Password: admin

Pages:
http://localhost:3000/dashboards           # Dashboard list
http://localhost:3000/datasources          # Data sources
http://localhost:3000/explore              # Query explorer
http://localhost:3000/alerting/list        # Alerts
```

---

## 📡 API Endpoints (JSON Responses)

### Admin Endpoints

```
📋 Episode List
http://localhost:8000/admin/episodes
Response: {
  "items": [
    {
      "id": 1,
      "title": "Episode Title",
      "podcast": "Local Podcasts",
      "duration_sec": 3120,
      "status": "completed",
      "segments_count": 245,
      "qa_count": 87,
      "created_at": "2026-01-06T21:30:00"
    }
  ]
}

📊 Job Status
http://localhost:8000/admin/status
Response: {
  "episode_id": "ep_001",
  "title": "Episode Title",
  "status": "processing",
  "phase": "transcribing",
  "percent": 45,
  "message": "Processing segment 120/245"
}

📺 Real-Time Progress Stream (SSE)
http://localhost:8000/admin/stream
↳ Server-Sent Events stream
↳ Real-time updates during ingestion
↳ Open in browser to see live progress

🏥 Health Monitoring (NEW!)
http://localhost:8000/admin/health/monitor
Response: {
  "healthy_count": 0,
  "unhealthy_count": 1,
  "total_active": 1,
  "jobs": [
    {
      "video_id": "ep_001",
      "healthy": false,
      "issue": "progress_stalled",
      "recommendation": "Progress stuck at 45% for 6 minutes..."
    }
  ]
}

🩺 Job Health Check
http://localhost:8000/admin/health/job/{video_id}
↳ Check if specific job is stuck/stalled
↳ Returns health status and recommendations

🔄 Auto-Recovery
http://localhost:8000/admin/health/recover/{video_id} (POST)
↳ Terminate and recover stuck job
↳ Use when job is frozen/crashed
```

### Audio Management

```
📁 List MP3 Files
http://localhost:8000/audio/list
Response: {
  "files": [
    {
      "name": "episode_001.mp3",
      "size_mb": 45.2,
      "duration": "52:30",
      "path": "/app/data/audio/episode_001.mp3"
    }
  ]
}
```

### Knowledge Graph Endpoints

```
🔍 Search Entities
http://localhost:8000/kg/entities/search?q=tehnologija
http://localhost:8000/kg/entities/search?q=AI&entity_type=topic&limit=20

Response: {
  "entities": [
    {
      "id": 1,
      "name": "Umjetna inteligencija",
      "entity_type": "topic",
      "episode_count": 5
    }
  ]
}

🕸️ Entity Details
http://localhost:8000/kg/entities/1
Response: {
  "entity": {
    "name": "Umjetna inteligencija",
    "canonical_name": "umjetna inteligencija",
    "entity_type": "topic"
  },
  "episodes": [...],
  "relationships": [...]
}

📊 Episode Entities
http://localhost:8000/kg/episode/1/entities
Response: {
  "episode_id": 1,
  "entities": [
    {
      "id": 1,
      "name": "AI",
      "entity_type": "topic",
      "mention_count": 15,
      "importance_score": 1.5
    }
  ]
}

🎯 Episode Topics
http://localhost:8000/kg/episode/1/topics
Response: {
  "episode_id": 1,
  "topics": [
    {
      "id": 1,
      "name": "Tehnologija",
      "description": "Technology and innovation",
      "relevance_score": 0.8
    }
  ]
}

🕸️ Co-occurrence Network
http://localhost:8000/kg/graph/cooccurrences?min_count=2&limit=50
Response: {
  "edges": [
    {
      "source": "AI",
      "target": "Machine Learning",
      "weight": 12
    }
  ]
}
```

---

## 🧪 Testing Endpoints

### Quick Health Check
```bash
# Terminal command (use in browser with extensions like RESTClient)
curl http://localhost:8000/health
curl http://localhost:8000/admin/database/health
```

### API Documentation
```
📚 Interactive API Docs (Swagger)
http://localhost:8000/docs
↳ Auto-generated from FastAPI
↳ Try endpoints directly in browser
↳ See request/response schemas

📄 ReDoc Alternative
http://localhost:8000/redoc
↳ Beautiful API documentation
↳ Better for reading/sharing
```

---

## 🔍 Monitoring Workflow

### 1. **Quick System Check**
```
1. Visit: http://localhost:8000/health
   ✅ Should return: {"status": "ok"}

2. Visit: http://localhost:8000/admin/database/health
   ✅ Check episode counts and DB size
```

### 2. **Start Ingestion**
```
1. Visit: http://localhost:8000/ingest.html
2. Click "Ingest" button
3. Open new tab: http://localhost:8000/admin/stream
   ↳ See real-time progress
```

### 3. **Monitor Progress**
```
1. Admin Dashboard: http://localhost:8000/admin.html
   ↳ Episode list with status
   ↳ System statistics

2. Prometheus Metrics: http://localhost:9090
   Query: rate(http_requests_total[5m])
   ↳ See request rate

3. Grafana: http://localhost:3000
   ↳ Visual dashboards
   ↳ Historical data
```

### 4. **Check Results**
```
1. Episode List: http://localhost:8000/admin/episodes
   ✅ Verify status: "completed"

2. Database Health: http://localhost:8000/admin/database/health
   ✅ Check counts increased

3. Knowledge Graph: 
   http://localhost:8000/kg/entities/search?q=test
   ✅ Verify entities extracted
```

---

## 🎯 Most Useful URLs for Daily Monitoring

### Top 5 Monitoring URLs:
```
1. 🏠 http://localhost:8000/admin.html
   ↳ Main dashboard with everything

2. 📊 http://localhost:8000/metrics
   ↳ Raw metrics for analysis

3. 📈 http://localhost:9090/graph
   ↳ Prometheus queries

4. 🎨 http://localhost:3000
   ↳ Grafana visual dashboards

5. 📺 http://localhost:8000/admin/stream
   ↳ Real-time ingestion progress
```

---

## 🛠️ Troubleshooting URLs

```
❌ Service Down?
http://localhost:8000/health
↳ If fails: docker compose ps

🔧 Database Issues?
http://localhost:8000/admin/database/health
↳ Check connection and size

📉 Slow Performance?
http://localhost:9090/graph
Query: http_request_latency_seconds
↳ Find slow endpoints

🐛 Jobs Stuck?
http://localhost:8000/admin/status
↳ Check current job phase

💾 Disk Space?
http://localhost:8000/admin/database/health
↳ Monitor database_size_mb
```

---

## 📱 Browser Monitoring Setup

### Chrome/Firefox Extensions Recommended:
- **JSON Viewer** - Pretty-print JSON responses
- **RESTClient** - Test API endpoints
- **Prometheus Monitor** - Track metrics
- **Server-Sent Events Inspector** - Debug SSE streams

### Bookmarks to Create:
```javascript
// Save these as bookmarks for quick access:
Health:      http://localhost:8000/health
DB Health:   http://localhost:8000/admin/database/health
Episodes:    http://localhost:8000/admin/episodes
Metrics:     http://localhost:8000/metrics
Prometheus:  http://localhost:9090
Grafana:     http://localhost:3000
Admin:       http://localhost:8000/admin.html
```

---

## 🔄 Auto-Refresh Pages

### Pages That Auto-Update:
- ✅ `/admin.html` - Refreshes every 30 seconds
- ✅ `/admin/stream` - Real-time SSE updates
- ✅ Prometheus `/graph` - Set refresh interval
- ✅ Grafana dashboards - Set refresh interval

### Manual Refresh Needed:
- `/admin/episodes` - Click "Refresh" button
- `/admin/database/health` - Click "Refresh"
- `/kg/*` endpoints - Call API again

---

## 📊 Sample Monitoring Queries

### Prometheus Queries (Use in http://localhost:9090/graph):

```promql
# Request rate (requests per second)
rate(http_requests_total[5m])

# 95th percentile latency
histogram_quantile(0.95, http_request_latency_seconds)

# Error rate
rate(http_requests_total{http_status=~"5.."}[5m])

# Requests by endpoint
sum by (endpoint) (rate(http_requests_total[5m]))

# Slow endpoints (>1 second)
http_request_latency_seconds > 1
```

---

## 🎉 Quick Start Monitoring Checklist

After starting the system:

1. ✅ Visit http://localhost:8000 - Verify UI loads
2. ✅ Visit http://localhost:8000/health - Check API
3. ✅ Visit http://localhost:9090/targets - Verify scraping
4. ✅ Visit http://localhost:3000 - Login to Grafana
5. ✅ Visit http://localhost:8000/docs - Explore API

**All endpoints ready!** 🚀
