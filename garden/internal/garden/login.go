package garden

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/netip"
	"reflect"
	"slices"
	"sync"
	"time"

	"github.com/veridian69/cairn/garden/internal/invite"
	"github.com/veridian69/cairn/garden/internal/login"
)

// Starts and collects have independent per-source buckets. The collection allowance also covers
// clients sharing a proxy address and polling for recently approved requests.
const (
	loginStartBurst        = 5
	loginStartsPerMinute   = 10
	loginCollectBurst      = 32
	loginCollectsPerMinute = 240
	maxLoginRateSources    = 1024
)

type loginSourceLimits struct {
	mu        sync.Mutex
	buckets   map[netip.Addr]*enrolBucket
	nextSweep time.Time
}

func (l *loginSourceLimits) allow(source netip.Addr, now time.Time, burst, refill float64) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	bucket := l.buckets[source]
	if bucket == nil {
		if len(l.buckets) == maxLoginRateSources && !now.Before(l.nextSweep) {
			// An idle bucket would be full again by now. Keep active limits even at capacity.
			for addr, entry := range l.buckets {
				if now.Sub(entry.at) >= time.Minute {
					delete(l.buckets, addr)
				}
			}
			l.nextSweep = now.Add(time.Second)
		}
		if len(l.buckets) == maxLoginRateSources {
			return false
		}
		if l.buckets == nil {
			l.buckets = make(map[netip.Addr]*enrolBucket)
		}
		bucket = &enrolBucket{}
		l.buckets[source] = bucket
	}
	return bucket.allowRate(now, burst, refill)
}

func (s *Server) login(w http.ResponseWriter, r *http.Request) {
	data, ok := s.enrolmentBody(w, r)
	if !ok {
		return
	}
	if r.URL.Path == "/login" {
		s.startLogin(w, r, data)
		return
	}
	s.collectLogin(w, r, data)
}

func (s *Server) startLogin(w http.ResponseWriter, r *http.Request, data []byte) {
	var req login.StartRequest
	if checkJSON(data, reflect.TypeOf(req)) != nil || json.Unmarshal(data, &req) != nil {
		enrolError(w, http.StatusBadRequest, "invalid_request", "expected protocol, public_key and harness")
		return
	}
	if req.Protocol != login.Protocol {
		enrolError(w, http.StatusUpgradeRequired, "upgrade_required", "this gateway needs a Garden client with login answer codes")
		return
	}
	key, err := login.DecodeKey(req.PublicKey)
	if err != nil {
		enrolError(w, http.StatusBadRequest, "invalid_request", err.Error())
		return
	}
	reply := login.StartResponse{Harnesses: invite.Harnesses, NameRule: invite.NameRule}
	if !slices.Contains(reply.Harnesses, req.Harness) {
		writeEnrolJSON(w, http.StatusBadRequest, reply)
		return
	}
	peer, _ := netip.ParseAddrPort(r.RemoteAddr)
	now := s.now()
	if !s.loginStartLimits.allow(login.SourceIP(peer), now, loginStartBurst, loginStartsPerMinute) {
		w.Header().Set("Retry-After", "6")
		enrolError(w, http.StatusTooManyRequests, "rate_limited", "too many login requests; try again shortly")
		return
	}
	if err := login.ValidateClientKey(key); err != nil {
		enrolError(w, http.StatusBadRequest, "invalid_request", err.Error())
		return
	}
	request, err := login.Start(s.cfg.LoginsDir, req, s.loginCADigest, peer, now)
	switch {
	case errors.Is(err, login.ErrSourceFull):
		enrolError(w, http.StatusConflict, "source_full", err.Error())
	case errors.Is(err, login.ErrFull):
		enrolError(w, http.StatusConflict, "queue_full", err.Error())
	case errors.Is(err, login.ErrConflict):
		enrolError(w, http.StatusConflict, "conflict", err.Error())
	case err != nil:
		enrolError(w, http.StatusServiceUnavailable, "unavailable", "Garden login requests are unavailable")
	default:
		reply.RequestID = request.ID
		reply.ExpiresAt = request.ExpiresAt
		writeEnrolJSON(w, http.StatusOK, reply)
	}
}

func (s *Server) collectLogin(w http.ResponseWriter, r *http.Request, data []byte) {
	var req login.CollectRequest
	if checkJSON(data, reflect.TypeOf(req)) != nil || json.Unmarshal(data, &req) != nil || !login.ValidRequestID(req.RequestID) {
		enrolError(w, http.StatusBadRequest, "invalid_request", "expected a Garden login request_id")
		return
	}
	peer, _ := netip.ParseAddrPort(r.RemoteAddr)
	now := s.now()
	if !s.loginCollectLimits.allow(login.SourceIP(peer), now, loginCollectBurst, loginCollectsPerMinute) {
		w.Header().Set("Retry-After", "5")
		enrolError(w, http.StatusTooManyRequests, "rate_limited", "too many login collections; try again shortly")
		return
	}
	request, err := login.Find(s.cfg.LoginsDir, req.RequestID, s.loginCADigest, now)
	switch {
	case errors.Is(err, login.ErrMissing):
		enrolError(w, http.StatusGone, "denied_or_expired", err.Error())
	case err != nil:
		enrolError(w, http.StatusServiceUnavailable, "unavailable", "Garden login requests are unavailable")
	case request.Approval == nil || s.principalMap()[request.Approval.Record.PrincipalID] != request.Approval.Record.Name:
		writeEnrolJSON(w, http.StatusOK, login.CollectResponse{Status: login.Pending})
	default:
		approval := request.Approval
		writeEnrolJSON(w, http.StatusOK, login.CollectResponse{
			Status: login.Approved, PublicKey: approval.PublicKey, Record: &approval.Record,
			Name: approval.Record.Name, Harness: approval.Record.Harness,
			InstanceID: s.binding.InstanceID, Scope: &s.binding.Scope, Classification: s.binding.Classification,
		})
	}
}
