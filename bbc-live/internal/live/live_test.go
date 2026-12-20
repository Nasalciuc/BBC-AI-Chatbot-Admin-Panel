package live

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Nasalciuc/BBC-AI-Chatbot-Admin-Panel/bbc-live/internal/redistest"
	"github.com/Nasalciuc/BBC-AI-Chatbot-Admin-Panel/bbc-live/internal/resp"
	"github.com/Nasalciuc/BBC-AI-Chatbot-Admin-Panel/bbc-live/internal/token"
)

func TestMain(m *testing.M) {
	code := m.Run()
	redistest.Stop()
	os.Exit(code)
}

var (
	secret = []byte("live-test-secret")
)

const (
	vid1   = "3f1c2a7e-8b4d-4c1e-9a2f-6d5e4c3b2a10"
	vid2   = "4a2d3b8f-9c5e-4d2f-8b3a-7e6f5d4c3b21"
	agentA = "aaaaaaaa-0000-4000-8000-000000000001"
	agentB = "aaaaaaaa-0000-4000-8000-000000000002"
)

type clock struct{ t atomic.Int64 }

func (c *clock) now() time.Time { return time.Unix(c.t.Load(), 0) }
func (c *clock) add(s int64)    { c.t.Add(s) }

func setup(t *testing.T) (*Server, *clock, *resp.Client) {
	t.Helper()
	o, err := resp.ParseURL(redistest.URL(t))
	if err != nil {
		t.Fatal(err)
	}
	rc := resp.New(o)
	t.Cleanup(func() { _ = rc.Close() })
	c := &clock{}
	c.t.Store(time.Now().Unix())
	s := &Server{
		Store: &Store{R: rc, Now: c.now}, Hub: NewHub(), Secret: secret,
		Origins: map[string]bool{"https://www.example-site.test": true}, Now: c.now,
		Log:      slog.New(slog.NewTextHandler(io.Discard, nil)),
		PollWait: 2 * time.Second, Recheck: 300 * time.Millisecond, MinBeatGap: 5 * time.Second,
	}
	return s, c, rc
}

func visitorPass(c *clock, vid string) string {
	n := c.now().Unix()
	return token.IssuePassForTests(vid, n-10, n+86400, secret)
}

func agentToken(c *clock, user, role, tunnel string) string {
	n := c.now().Unix()
	return token.IssueAgentForTests(token.Agent{User: user, Role: role, Tunnel: tunnel, IssuedAt: n, Expires: n + 60}, secret)
}

func do(t *testing.T, h http.Handler, method, path string, headers map[string]string, body any) *httptest.ResponseRecorder {
	t.Helper()
	var rd io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		rd = bytes.NewReader(b)
	}
	req := httptest.NewRequest(method, path, rd)
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	return w
}

func decode(t *testing.T, w *httptest.ResponseRecorder) map[string]any {
	t.Helper()
	var out map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
		t.Fatalf("%d %q: %v", w.Code, w.Body.String(), err)
	}
	return out
}

// ── the contract ────────────────────────────────────────────────────

func TestTheScriptsAreTheContracts(t *testing.T) {
	for _, name := range []string{"beat.lua", "list.lua", "claim.lua", "release.lua", "dismiss.lua", "take_inbox.lua",
		"visit.lua", "close.lua"} {
		mine, err := luaFiles.ReadFile("lua/" + name)
		if err != nil {
			t.Fatal(err)
		}
		theirs, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts", "live", name))
		if err != nil {
			t.Fatal(err)
		}
		if !bytes.Equal(mine, theirs) {
			t.Errorf("internal/live/lua/%s differs from contracts/live/%s: copy the contract", name, name)
		}
	}
}

// ── what the widget sends ───────────────────────────────────────────

func TestABeatListsTheVisitorWithOnlyWhatThePanelMayShow(t *testing.T) {
	s, c, _ := setup(t)
	h := s.Handler()
	beat := map[string]any{
		"page": "/flights/new-york-istanbul?email=dana@example.com#top", "from": "JFK", "to": "ist",
		"depart": "2026-12-14", "return": "14 Dec", "cabin": "business", "pax": 2, "source": "kayak",
		"device": "phone", "site": "bbc", "chat_open": false, "has_chat": false, "name": "Dana Example",
	}
	w := do(t, h, "POST", "/v1/beat", map[string]string{"X-Live-Pass": visitorPass(c, vid1)}, beat)
	if w.Code != http.StatusOK {
		t.Fatalf("beat: %d %s", w.Code, w.Body.String())
	}
	c.add(30)
	w = do(t, h, "GET", "/v1/live", map[string]string{"Authorization": "Bearer " + agentToken(c, agentA, "sales", "sales")}, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("list: %d %s", w.Code, w.Body.String())
	}
	body := w.Body.String()
	for _, leak := range []string{"dana@example.com", "Dana Example", "#top", "14 Dec", `"to":"ist"`, "email"} {
		if bytes.Contains([]byte(body), []byte(leak)) {
			t.Errorf("the list carries %q: %s", leak, body)
		}
	}
	out := decode(t, w)
	data := out["data"].([]any)
	if len(data) != 1 {
		t.Fatalf("listed %d", len(data))
	}
	v := data[0].(map[string]any)
	trip := v["trip"].(map[string]any)
	if v["page"] != "/flights/new-york-istanbul" || trip["from"] != "JFK" || trip["to"] != nil ||
		trip["depart"] != "2026-12-14" || trip["pax"] != float64(2) || v["source"] != "kayak" ||
		v["seconds_on_site"] != float64(30) || v["claimed_by"] != nil {
		t.Errorf("listed %v", v)
	}
}

func TestABeatCarriesThePageKindAndTheStepsTakenNeverWhatWasTyped(t *testing.T) {
	s, c, _ := setup(t)
	// A time whose digits hold "555", as the clock's often do (first_at and last_at go out with the list), near now:
	// what was typed is looked for whole below, never as digits a timestamp carries.
	n := time.Now().Unix()
	c.t.Store(n - n%1000 + 555)
	h := s.Handler()
	beat := map[string]any{
		"page": "/search", "source": "site", "page_type": "search",
		"activity": "search:JFK-LHR:2026-12-14;quote_opened;dana@example.com;quote_step:2;call me at 555 0100;" +
			"quote_invalid:phone|dates;contact:sms;quote_failed:network",
	}
	if w := do(t, h, "POST", "/v1/beat", map[string]string{"X-Live-Pass": visitorPass(c, vid1)}, beat); w.Code != http.StatusOK {
		t.Fatalf("beat: %d %s", w.Code, w.Body.String())
	}
	w := do(t, h, "GET", "/v1/live", map[string]string{"Authorization": "Bearer " + agentToken(c, agentA, "sales", "sales")}, nil)
	body := w.Body.String()
	for _, leak := range []string{"dana@example.com", "call me", "555 0100", "contact:sms"} {
		if strings.Contains(body, leak) {
			t.Errorf("the list carries %q: %s", leak, body)
		}
	}
	v := decode(t, w)["data"].([]any)[0].(map[string]any)
	got := fmt.Sprint(v["activity"])
	if v["page_type"] != "search" ||
		got != "[search:JFK-LHR:2026-12-14 quote_opened quote_step:2 quote_invalid:phone|dates quote_failed:network]" {
		t.Errorf("listed page_type=%v activity=%v", v["page_type"], got)
	}
}

// The owner's agent-first test (the API's app/services/agent_first_test.py): a beat says when Alex's card may
// come, and the panel shows the agent how long they have. Only a whole number of seconds near now passes.
func TestABeatSaysWhenAlexComesOnlyNearNow(t *testing.T) {
	s, c, _ := setup(t)
	h := s.Handler()
	now := c.now().Unix()
	beat := map[string]any{"page": "/", "source": "site", "alex_at": now + 120}
	if w := do(t, h, "POST", "/v1/beat", map[string]string{"X-Live-Pass": visitorPass(c, vid1)}, beat); w.Code != http.StatusOK {
		t.Fatalf("beat: %d %s", w.Code, w.Body.String())
	}
	w := do(t, h, "GET", "/v1/live", map[string]string{"Authorization": "Bearer " + agentToken(c, agentA, "sales", "sales")}, nil)
	v := decode(t, w)["data"].([]any)[0].(map[string]any)
	if v["alex_at"] != float64(now+120) {
		t.Errorf("listed alex_at=%v, want %d", v["alex_at"], now+120)
	}
	at := time.Unix(now, 0)
	for _, bad := range []float64{0, -5, float64(now) + 120.5, float64(now + AlexAtSlack + 1), float64(now - AlexAtSlack - 1)} {
		if got := cleanAlexAt(bad, at); got != 0 {
			t.Errorf("kept alex_at %v as %d", bad, got)
		}
	}
	if got := cleanAlexAt(float64(now+600), at); got != now+600 {
		t.Errorf("the API's longest wait dropped: %d", got)
	}
	// Rule 5: a beat without it lists without it (the field is left out, never 0).
	c.add(10)
	if w := do(t, h, "POST", "/v1/beat", map[string]string{"X-Live-Pass": visitorPass(c, vid1)}, map[string]any{"page": "/"}); w.Code != http.StatusOK {
		t.Fatalf("beat: %d", w.Code)
	}
	w = do(t, h, "GET", "/v1/live", map[string]string{"Authorization": "Bearer " + agentToken(c, agentA, "sales", "sales")}, nil)
	if _, has := decode(t, w)["data"].([]any)[0].(map[string]any)["alex_at"]; has {
		t.Errorf("alex_at listed for a beat without it: %s", w.Body.String())
	}
}

// What came of Alex's card on this visit: the panel lists the visitors it didn't start a chat with. The time it
// showed is bbc-live's (the visitor's clock may be off): a beat says how long ago, the list how long ago now.
func TestABeatSaysWhatCameOfAlexsCard(t *testing.T) {
	s, c, _ := setup(t)
	h := s.Handler()
	listed := func() map[string]any {
		t.Helper()
		w := do(t, h, "GET", "/v1/live", map[string]string{"Authorization": "Bearer " + agentToken(c, agentA, "sales", "sales")}, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("list: %d %s", w.Code, w.Body.String())
		}
		return decode(t, w)["data"].([]any)[0].(map[string]any)
	}
	beat := func(b map[string]any) {
		t.Helper()
		if w := do(t, h, "POST", "/v1/beat", map[string]string{"X-Live-Pass": visitorPass(c, vid1)}, b); w.Code != http.StatusOK {
			t.Fatalf("beat: %d %s", w.Code, w.Body.String())
		}
	}
	beat(map[string]any{"page": "/", "source": "kayak", "alex_card": "shown", "alex_card_s": 45, "alex_trigger": "kayak"})
	c.add(10)
	if v := listed(); v["alex_card"] != "shown" || v["alex_card_s"] != float64(55) || v["alex_trigger"] != "kayak" {
		t.Errorf("listed %v", v)
	}
	// "Not now" to it: the next beat says so; the time it showed stays.
	beat(map[string]any{"page": "/", "alex_card": "dismissed", "alex_card_s": 55, "alex_trigger": "kayak"})
	if v := listed(); v["alex_card"] != "dismissed" || v["alex_card_s"] != float64(55) {
		t.Errorf("listed %v", v)
	}
	// Shown this second: 0 seconds is listed as 0, not left out.
	c.add(10)
	beat(map[string]any{"page": "/", "alex_card": "shown", "alex_card_s": 0, "alex_trigger": "note"})
	if v := listed(); v["alex_card_s"] != float64(0) || v["alex_trigger"] != "note" {
		t.Errorf("listed %v", v)
	}
	// Rule 5: a beat without it lists without it (the fields left out, never 0 or "").
	c.add(10)
	beat(map[string]any{"page": "/"})
	v := listed()
	for _, k := range []string{"alex_card", "alex_card_s", "alex_trigger"} {
		if _, has := v[k]; has {
			t.Errorf("%s listed for a beat without Alex's card: %v", k, v)
		}
	}
}

// The panel's groups (the owner, 25 Nov 2026): the browser's time zone (Australia and New Zealand) and a browser that
// was on the site before. A zone of another shape is dropped; each beat says both again.
func TestABeatSaysTheTimeZoneAndAReturn(t *testing.T) {
	s, c, _ := setup(t)
	h := s.Handler()
	listed := func() map[string]any {
		t.Helper()
		w := do(t, h, "GET", "/v1/live", map[string]string{"Authorization": "Bearer " + agentToken(c, agentA, "sales", "sales")}, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("list: %d %s", w.Code, w.Body.String())
		}
		return decode(t, w)["data"].([]any)[0].(map[string]any)
	}
	beat := func(b map[string]any) {
		t.Helper()
		if w := do(t, h, "POST", "/v1/beat", map[string]string{"X-Live-Pass": visitorPass(c, vid1)}, b); w.Code != http.StatusOK {
			t.Fatalf("beat: %d %s", w.Code, w.Body.String())
		}
	}
	beat(map[string]any{"page": "/", "device": "computer", "tz": "Australia/Sydney", "returning": true})
	if v := listed(); v["tz"] != "Australia/Sydney" || v["returning"] != true {
		t.Errorf("listed %v", v)
	}
	for _, zone := range []string{"America/Argentina/Buenos_Aires", "UTC", "Pacific/Auckland"} {
		c.add(10)
		beat(map[string]any{"page": "/", "tz": zone})
		if v := listed(); v["tz"] != zone {
			t.Errorf("%s listed as %v", zone, v["tz"])
		}
	}
	// Rule 5: a zone of another shape, and a beat without either, list without them (left out, never "" or false).
	for _, zone := range []string{"Australia/Sydney; x", "../../etc", "a/b/c/d", "Sydney Australia"} {
		c.add(10)
		beat(map[string]any{"page": "/", "tz": zone})
		v := listed()
		if _, has := v["tz"]; has {
			t.Errorf("%q listed as %v", zone, v["tz"])
		}
		if _, has := v["returning"]; has {
			t.Errorf("returning listed for a beat without it: %v", v)
		}
	}
}

// The widget's last beat says the chat started, and no beat follows it: one sent before it that lands after it must
// not take it back, or the visitor is listed and claimable again (CodeRabbit #278).
func TestAChatOnceStartedStaysForTheVisit(t *testing.T) {
	s, c, _ := setup(t)
	h := s.Handler()
	beat := func(hasChat bool) {
		t.Helper()
		b := map[string]any{"page": "/", "has_chat": hasChat, "alex_card": "shown", "alex_card_s": 40}
		if w := do(t, h, "POST", "/v1/beat", map[string]string{"X-Live-Pass": visitorPass(c, vid1)}, b); w.Code != http.StatusOK {
			t.Fatalf("beat: %d %s", w.Code, w.Body.String())
		}
	}
	beat(true)
	c.add(10)
	beat(false) // late: sent before the chat started
	w := do(t, h, "GET", "/v1/live", map[string]string{"Authorization": "Bearer " + agentToken(c, agentA, "sales", "sales")}, nil)
	if v := decode(t, w)["data"].([]any)[0].(map[string]any); v["has_chat"] != true {
		t.Errorf("a late beat took the chat back: %v", v)
	}
	w = do(t, h, "POST", "/v1/claim", map[string]string{"Authorization": "Bearer " + agentToken(c, agentA, "sales", "sales")},
		map[string]any{"visitor_id": vid1})
	if w.Code != http.StatusConflict || decode(t, w)["state"] != "in_a_chat" {
		t.Errorf("claimed a visitor in a chat: %d %s", w.Code, w.Body.String())
	}
	// Rule 5: a visit with no chat beats has_chat false as before.
	beatOther := map[string]any{"page": "/", "has_chat": false}
	if w := do(t, h, "POST", "/v1/beat", map[string]string{"X-Live-Pass": visitorPass(c, vid2)}, beatOther); w.Code != http.StatusOK {
		t.Fatalf("beat: %d", w.Code)
	}
	w = do(t, h, "GET", "/v1/live", map[string]string{"Authorization": "Bearer " + agentToken(c, agentA, "sales", "sales")}, nil)
	for _, row := range decode(t, w)["data"].([]any) {
		v := row.(map[string]any)
		if v["visitor_id"] == vid2 && v["has_chat"] != false {
			t.Errorf("a visit without a chat listed in one: %v", v)
		}
	}
}

func TestOnlyAKnownStateShownWithinADayIsKept(t *testing.T) {
	now := time.Unix(1_800_000_000, 0)
	for _, bad := range []struct {
		state string
		ago   float64
	}{{"", 10}, {"answered", 10}, {"SHOWN", 10}, {"shown", -1}, {"shown", 12.5}, {"shown", AlexCardOldest + 1}} {
		if st, at, tr := cleanAlexCard(bad.state, bad.ago, "kayak", now); st != "" || at != 0 || tr != "" {
			t.Errorf("kept %q %v as %q %d %q", bad.state, bad.ago, st, at, tr)
		}
	}
	if st, at, tr := cleanAlexCard("engaged", 0, "note", now); st != "engaged" || at != now.Unix() || tr != "note" {
		t.Errorf("engaged now: %q %d %q", st, at, tr)
	}
	if st, at, _ := cleanAlexCard("dismissed", AlexCardOldest, "exit", now); st != "dismissed" || at != now.Unix()-AlexCardOldest {
		t.Errorf("a day ago: %q %d", st, at)
	}
	// A moment it doesn't know drops the moment, not the card.
	if st, at, tr := cleanAlexCard("shown", 30, "popup", now); st != "shown" || at != now.Unix()-30 || tr != "" {
		t.Errorf("unknown moment: %q %d %q", st, at, tr)
	}
}

func TestOnlyKnownPageKindsAndTheLastStepsAreKept(t *testing.T) {
	if got := cleanBeat(vid1, beatIn{PageType: "checkout"}).PageType; got != "" {
		t.Errorf("page_type %q", got)
	}
	steps := make([]string, 15)
	for i := range steps {
		steps[i] = fmt.Sprintf("quote_step:%d", i+1)
	}
	got := strings.Split(cleanActivity(strings.Join(steps, ";")), ";")
	if len(got) != ActivitySteps || got[0] != "quote_step:4" || got[ActivitySteps-1] != "quote_step:15" {
		t.Errorf("kept %v", got)
	}
	// The API's bounds (app/security/metadata.py): steps 1 to 20, six kinds at most, a route with one known end.
	for _, ok := range []string{"quote_step:20", "quote_invalid:name|email|phone|origin|destination|dates"} {
		if cleanActivity(ok) != ok {
			t.Errorf("dropped %q", ok)
		}
	}
	for _, bad := range []string{"quote_step:0", "quote_step:21", "quote_step:05", "search:?-?",
		"quote_invalid:name|email|phone|origin|destination|dates|cabin"} {
		if cleanActivity(bad) != "" {
			t.Errorf("kept %q", bad)
		}
	}
	if cleanActivity(strings.Repeat("quote_opened;", 60)) != "" {
		t.Error("a line over 600 characters is dropped whole")
	}
	for _, ok := range []string{"search", "search:?-IST", "search:JFK-?:2026-12-14", "search:2026-12-14", "contact",
		"contact:whatsapp", "quote_invalid", "quote_submitted", "quote_submitting"} {
		if cleanActivity(ok) != ok {
			t.Errorf("dropped %q", ok)
		}
	}
	for _, bad := range []string{"search:jfk-lhr", "search:JFK-LHR:14 Dec", "quote_step:123", "quote_invalid:ssn",
		"quote_failed", "contact:+15550100", " quote_opened"} {
		if cleanActivity(bad) != "" {
			t.Errorf("kept %q", bad)
		}
	}
	// Rule 5: a beat with neither stays as it was, and lists without them.
	if v := cleanBeat(vid1, beatIn{Page: "/"}); v.PageType != "" || v.Activity != "" {
		t.Errorf("%+v", v)
	}
}

func TestAVisitorGoneQuietLeavesTheList(t *testing.T) {
	s, c, _ := setup(t)
	if err := s.Store.Beat(context.Background(), Visit{ID: vid1, Page: "/", Source: "site"}); err != nil {
		t.Fatal(err)
	}
	c.add(Window - 1)
	if l, err := s.Store.Live(context.Background()); err != nil || len(l) != 1 {
		t.Fatalf("still on the site: %v %v", l, err)
	}
	c.add(2)
	if l, err := s.Store.Live(context.Background()); err != nil || len(l) != 0 {
		t.Fatalf("gone quiet: %v %v", l, err)
	}
}

func TestBeatsTooCloseCountOnce(t *testing.T) {
	s, c, _ := setup(t)
	h := s.Handler()
	hdr := map[string]string{"X-Live-Pass": visitorPass(c, vid1)}
	if w := do(t, h, "POST", "/v1/beat", hdr, map[string]any{"page": "/"}); w.Code != http.StatusOK {
		t.Fatal(w.Code)
	}
	if w := do(t, h, "POST", "/v1/beat", hdr, map[string]any{"page": "/"}); w.Code != http.StatusAccepted || decode(t, w)["counted"] != false {
		t.Fatalf("a beat a second later: %d %s", w.Code, w.Body.String())
	}
	c.add(6)
	if w := do(t, h, "POST", "/v1/beat", hdr, map[string]any{"page": "/"}); w.Code != http.StatusOK {
		t.Fatalf("after the gap: %d", w.Code)
	}
}

func TestTheWidgetRoutesWantAPass(t *testing.T) {
	s, c, _ := setup(t)
	h := s.Handler()
	n := c.now().Unix()
	expired := token.IssuePassForTests(vid1, n-90000, n-1, secret)
	forged := token.IssuePassForTests(vid1, n, n+60, []byte("not-the-secret"))
	oddID := token.IssuePassForTests("live:claims:x", n, n+60, secret)
	for _, tok := range []string{"", expired, forged, oddID, agentToken(c, agentA, "sales", "sales")} {
		for _, route := range []struct{ method, path string }{{"POST", "/v1/beat"}, {"GET", "/v1/inbox"}, {"POST", "/v1/dismiss"}} {
			w := do(t, h, route.method, route.path, map[string]string{"X-Live-Pass": tok}, map[string]any{"page": "/"})
			if w.Code != http.StatusUnauthorized {
				t.Errorf("%s %s with %q: %d", route.method, route.path, tok, w.Code)
			}
		}
	}
	// The chat's own visitor token is not a pass, under either header.
	v1 := "v1." + vid1 + ".1763699900.1763786300.0531d430f604fa6d443d52c7023ad87e985aa10be420abb4c0d3e42ca828d15c"
	for _, hdr := range []string{"X-Live-Pass", "X-Visitor-Token"} {
		if w := do(t, h, "POST", "/v1/beat", map[string]string{hdr: v1}, map[string]any{}); w.Code != http.StatusUnauthorized {
			t.Errorf("a chat token under %s: %d", hdr, w.Code)
		}
	}
	s.Secret = nil
	if w := do(t, h, "POST", "/v1/beat", map[string]string{"X-Live-Pass": visitorPass(c, vid1)}, map[string]any{}); w.Code != http.StatusServiceUnavailable {
		t.Errorf("no secret: %d", w.Code)
	}
}

// ── what the panel asks ─────────────────────────────────────────────

func TestOnlyPanelRolesSeeTheListAndOnlySalesHoldsAVisitor(t *testing.T) {
	s, c, _ := setup(t)
	h := s.Handler()
	if err := s.Store.Beat(context.Background(), Visit{ID: vid1, Page: "/", Source: "site"}); err != nil {
		t.Fatal(err)
	}
	cases := []struct {
		role, tunnel string
		list, claim  int
	}{
		{"sales", "sales", 200, 200}, {"sales", "all", 200, 200}, {"owner", "all", 200, 403},
		{"supervisor", "sales", 200, 403}, {"support", "support", 403, 403}, {"sales", "support", 200, 403},
		{"qa", "all", 403, 403},
	}
	for i, k := range cases {
		user := "aaaaaaaa-0000-4000-8000-00000000010" + strconv.Itoa(i)
		auth := map[string]string{"Authorization": "Bearer " + agentToken(c, user, k.role, k.tunnel)}
		if w := do(t, h, "GET", "/v1/live", auth, nil); w.Code != k.list {
			t.Errorf("%s/%s list: %d", k.role, k.tunnel, w.Code)
		}
		w := do(t, h, "POST", "/v1/claim", auth, map[string]string{"visitor_id": vid1})
		// An allowed claim on a visitor an earlier case already took answers 409: allowed, too.
		allowed := w.Code == k.claim || (k.claim == 200 && w.Code == http.StatusConflict)
		if !allowed {
			t.Errorf("%s/%s claim: %d %s", k.role, k.tunnel, w.Code, w.Body.String())
		}
	}
	if w := do(t, h, "GET", "/v1/live", map[string]string{"Authorization": "Bearer nope"}, nil); w.Code != http.StatusUnauthorized {
		t.Errorf("a bad token: %d", w.Code)
	}
}

func TestAListReadNotesOnlyWhoMayHoldAVisitor(t *testing.T) {
	// The owner's agent-first test: Alex's card waits only while someone who may say hello is looking at the list
	// (the API reads live:greeters); a role that may only look, or another line, is not someone to wait for.
	s, c, rc := setup(t)
	h := s.Handler()
	ctx := context.Background()
	if _, err := rc.Do(ctx, "ZADD", GreetersKey, strconv.FormatInt(c.now().Unix()-GreetersKeep-1, 10), agentB); err != nil {
		t.Fatal(err)
	}
	cases := []struct {
		role, tunnel string
		noted        bool
	}{
		{"sales", "sales", true}, {"sales", "all", true}, {"owner", "all", false}, {"supervisor", "sales", false},
		{"sales", "support", false},
	}
	for i, k := range cases {
		user := "aaaaaaaa-0000-4000-8000-00000000020" + strconv.Itoa(i)
		auth := map[string]string{"Authorization": "Bearer " + agentToken(c, user, k.role, k.tunnel)}
		if w := do(t, h, "GET", "/v1/live", auth, nil); w.Code != http.StatusOK {
			t.Fatalf("%s/%s list: %d", k.role, k.tunnel, w.Code)
		}
		score, err := resp.Str(rc.Do(ctx, "ZSCORE", GreetersKey, user))
		switch {
		case k.noted && (err != nil || score != strconv.FormatInt(c.now().Unix(), 10)):
			t.Errorf("%s/%s: not noted at now (%q, %v)", k.role, k.tunnel, score, err)
		case !k.noted && !errors.Is(err, resp.ErrNil):
			t.Errorf("%s/%s: noted, though they may not say hello (%q, %v)", k.role, k.tunnel, score, err)
		}
	}
	if _, err := resp.Str(rc.Do(ctx, "ZSCORE", GreetersKey, agentB)); !errors.Is(err, resp.ErrNil) {
		t.Errorf("a reader from over a day ago is kept: %v", err)
	}
	if s.Counters.GreetersFailed.Load() != 0 {
		t.Errorf("greeters failed: %d", s.Counters.GreetersFailed.Load())
	}
}

func TestOneVisitorOneAgentEvenAtOnce(t *testing.T) {
	s, _, _ := setup(t)
	ctx := context.Background()
	if err := s.Store.Beat(ctx, Visit{ID: vid1, Page: "/", Source: "site"}); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	results := make(chan ClaimResult, 20)
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			r, err := s.Store.Claim(ctx, "agent-"+strconv.Itoa(i), vid1)
			if err != nil {
				t.Error(err)
			}
			results <- r
		}(i)
	}
	wg.Wait()
	close(results)
	won := 0
	for r := range results {
		switch r {
		case Claimed:
			won++
		case Taken:
		default:
			t.Errorf("unexpected %s", r)
		}
	}
	if won != 1 {
		t.Fatalf("%d agents hold the visitor", won)
	}
}

func TestAnAgentHoldsThreeAtMost(t *testing.T) {
	s, _, rc := setup(t)
	ctx := context.Background()
	vids := []string{"visitor-0001", "visitor-0002", "visitor-0003", "visitor-0004"}
	for _, v := range vids {
		if err := s.Store.Beat(ctx, Visit{ID: v, Page: "/", Source: "site"}); err != nil {
			t.Fatal(err)
		}
	}
	for i, v := range vids {
		r, err := s.Store.Claim(ctx, agentA, v)
		want := Claimed
		if i == 3 {
			want = Full
		}
		if err != nil || r != want {
			t.Fatalf("claim %d: %s %v, want %s", i, r, err, want)
		}
	}
	if r, _ := s.Store.Claim(ctx, agentA, vids[0]); r != Mine {
		t.Fatalf("again: %s", r)
	}
	if ok, err := s.Store.Release(ctx, agentB, vids[0]); err != nil || ok {
		t.Fatalf("a colleague can't release it: %v %v", ok, err)
	}
	if ok, err := s.Store.Release(ctx, agentA, vids[0]); err != nil || !ok {
		t.Fatalf("release: %v %v", ok, err)
	}
	if r, _ := s.Store.Claim(ctx, agentA, vids[3]); r != Claimed {
		t.Fatalf("after a release: %s", r)
	}
	// A claim that ran out frees its place too.
	if _, err := rc.Do(ctx, "DEL", claimKey(vids[1])); err != nil {
		t.Fatal(err)
	}
	if r, _ := s.Store.Claim(ctx, agentA, vids[0]); r != Claimed {
		t.Fatalf("after one ran out: %s", r)
	}
}

func TestAVisitorWhoLeftSaidNotNowOrChatsIsNotHeld(t *testing.T) {
	s, _, _ := setup(t)
	ctx := context.Background()
	if r, _ := s.Store.Claim(ctx, agentA, vid1); r != Gone {
		t.Fatalf("never beat: %s", r)
	}
	if err := s.Store.Beat(ctx, Visit{ID: vid1, Page: "/", Source: "site", HasChat: true}); err != nil {
		t.Fatal(err)
	}
	if r, _ := s.Store.Claim(ctx, agentA, vid1); r != InAChat {
		t.Fatalf("in a chat: %s", r)
	}
	if err := s.Store.Beat(ctx, Visit{ID: vid2, Page: "/", Source: "site"}); err != nil {
		t.Fatal(err)
	}
	if r, _ := s.Store.Claim(ctx, agentA, vid2); r != Claimed {
		t.Fatal(r)
	}
	if holder, err := s.Store.Dismiss(ctx, vid2); err != nil || holder != agentA {
		t.Fatalf("dismiss: %q %v", holder, err)
	}
	if r, _ := s.Store.Claim(ctx, agentB, vid2); r != Declined {
		t.Fatalf("after not now: %s", r)
	}
	l, err := s.Store.Live(ctx)
	if err != nil {
		t.Fatal(err)
	}
	for _, v := range l {
		if v.ID == vid2 && (!v.Dismissed || v.ClaimedBy != "") {
			t.Errorf("listed after not now: %+v", v)
		}
	}
}

// ── the hello reaching the widget ────────────────────────────────────

// send writes a hello the way the API does (contracts/live/send.lua), from the contract itself.
func send(t *testing.T, rc *resp.Client, agent, vid, msg string) int64 {
	t.Helper()
	src, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts", "live", "send.lua"))
	if err != nil {
		t.Fatal(err)
	}
	n, err := resp.Int(rc.Do(context.Background(), "EVAL", string(src), "5", claimKey(vid), dismissedKey(vid),
		inboxKey(vid), "live:hello:h1", "live:said:"+vid, agent, vid, msg, `{"hello":1}`, "900"))
	if err != nil {
		t.Fatal(err)
	}
	return n
}

func example(t *testing.T) string {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts", "live_inbox_message.json"))
	if err != nil {
		t.Fatal(err)
	}
	var compact bytes.Buffer
	if err := json.Compact(&compact, raw); err != nil {
		t.Fatal(err)
	}
	return compact.String()
}

// pass.lua is the API's (POST /chat/live: may this visitor id have a pass?); it runs here so its Lua meets a
// real Redis too.
func TestThePassScriptHoldsTheRules(t *testing.T) {
	_, _, rc := setup(t)
	ctx := context.Background()
	src, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts", "live", "pass.lua"))
	if err != nil {
		t.Fatal(err)
	}
	ask := func(vid, address string, proven bool, most int) int64 {
		t.Helper()
		shown := "0"
		if proven {
			shown = "1"
		}
		v, err := rc.Do(ctx, "EVAL", string(src), "2", "live:passed:"+vid, "rl:livepass:"+address+":h", shown, "86400", strconv.Itoa(most))
		if err != nil {
			t.Fatal(err)
		}
		return v.Int
	}
	third := "e2e00000-0000-4000-8000-000000000003"
	if n := ask(vid1, "a1", false, 2); n != 1 {
		t.Fatalf("a new id: %d", n)
	}
	if n := ask(vid1, "a1", false, 2); n != -1 {
		t.Fatalf("the id again, no pass shown: %d", n)
	}
	if n := ask(vid1, "a2", true, 2); n != 1 {
		t.Fatalf("its own pass shown: %d", n)
	}
	if ttl, _ := rc.Do(ctx, "TTL", "live:passed:"+vid1); ttl.Int < 86000 {
		t.Fatalf("the id stays bound a day: %d", ttl.Int)
	}
	if n := ask(vid2, "a1", false, 2); n != 1 {
		t.Fatalf("a second new id from one address: %d", n)
	}
	if n := ask(third, "a1", false, 2); n != -2 {
		t.Fatalf("a third: %d", n)
	}
	if ex, _ := rc.Do(ctx, "EXISTS", "live:passed:"+third); ex.Int != 0 {
		t.Fatal("a refused id is not bound")
	}
	if n := ask(vid1, "a1", true, 2); n != 1 {
		t.Fatalf("a renewal is no new id: %d", n)
	}
	if ttl, _ := rc.Do(ctx, "TTL", "rl:livepass:a1:h"); ttl.Int <= 0 || ttl.Int > 3600 {
		t.Fatalf("the count lives an hour: %d", ttl.Int)
	}
}

func TestTheSendScriptHoldsTheRules(t *testing.T) {
	s, _, rc := setup(t)
	ctx := context.Background()
	if err := s.Store.Beat(ctx, Visit{ID: vid1, Page: "/", Source: "site"}); err != nil {
		t.Fatal(err)
	}
	if n := send(t, rc, agentA, vid1, example(t)); n != -1 {
		t.Fatalf("not held: %d", n)
	}
	if r, _ := s.Store.Claim(ctx, agentA, vid1); r != Claimed {
		t.Fatal(r)
	}
	if n := send(t, rc, agentB, vid1, example(t)); n != -1 {
		t.Fatalf("a colleague: %d", n)
	}
	if n := send(t, rc, agentA, vid1, example(t)); n != 1 {
		t.Fatalf("send: %d", n)
	}
	if n := send(t, rc, agentA, vid1, example(t)); n != -3 {
		t.Fatalf("a second hello: %d", n)
	}
	if hello, err := resp.Str(rc.Do(ctx, "GET", "live:hello:h1")); err != nil || hello != `{"hello":1}` {
		t.Fatalf("the hello for /chat/init: %q %v", hello, err)
	}
	src, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts", "live", "take_hello.lua"))
	if err != nil {
		t.Fatal(err)
	}
	first, err := resp.Str(rc.Do(ctx, "EVAL", string(src), "1", "live:hello:h1"))
	if err != nil || first != `{"hello":1}` {
		t.Fatalf("take: %q %v", first, err)
	}
	if _, err := resp.Str(rc.Do(ctx, "EVAL", string(src), "1", "live:hello:h1")); err != resp.ErrNil {
		t.Fatalf("a hello answers one tap: %v", err)
	}
}

// botSend runs the API's bot_send.lua (an agent's own bot, bbc-chatbot-api app/services/live_bot.py) on this Redis.
// botSend runs bot_send.lua as the API does; `steps` is the visitor's activity the API judged them by (none: "").
func botSend(t *testing.T, rc *resp.Client, agent, vid, hello string, steps ...string) int64 {
	t.Helper()
	src, err := os.ReadFile(filepath.Join("..", "..", "..", "contracts", "live", "bot_send.lua"))
	if err != nil {
		t.Fatal(err)
	}
	n, err := resp.Int(rc.Do(context.Background(), "EVAL", string(src), "7", visitKey(vid), claimKey(vid),
		dismissedKey(vid), inboxKey(vid), "live:hello:"+hello, "live:said:"+vid, "live:bot:"+vid,
		"bot:"+agent, vid, `{"kind":"hello"}`, `{"hello":"`+hello+`"}`, "900", "86400", agent, strings.Join(steps, ";")))
	if err != nil {
		t.Fatal(err)
	}
	return n
}

func TestTheBotSendScriptHoldsTheRules(t *testing.T) {
	s, _, rc := setup(t)
	ctx := context.Background()
	if n := botSend(t, rc, agentA, vid1, "h1"); n != -1 {
		t.Fatalf("not on the site: %d", n)
	}
	third := "e2e00000-0000-4000-8000-000000000003"
	fourth := "e2e00000-0000-4000-8000-000000000004"
	for _, v := range []Visit{{ID: vid1, Page: "/", Source: "site"}, {ID: vid2, Page: "/", Source: "site"},
		{ID: third, Page: "/", Source: "site", HasChat: true}, {ID: fourth, Page: "/", Source: "site"}} {
		if err := s.Store.Beat(ctx, v); err != nil {
			t.Fatal(err)
		}
	}
	if n := botSend(t, rc, agentA, third, "h0"); n != -2 {
		t.Fatalf("in a chat: %d", n)
	}
	if r, _ := s.Store.Claim(ctx, agentB, vid2); r != Claimed {
		t.Fatal(r)
	}
	if n := botSend(t, rc, agentA, vid2, "h2"); n != -4 {
		t.Fatalf("a colleague's visitor: %d", n)
	}
	// The agent's own claim from the panel is theirs to greet by their bot.
	if r, _ := s.Store.Claim(ctx, agentA, fourth); r != Claimed {
		t.Fatal(r)
	}
	if n := botSend(t, rc, agentA, fourth, "h4"); n != 1 {
		t.Fatalf("the agent's own visitor: %d", n)
	}
	if n := botSend(t, rc, agentA, vid1, "h1"); n != 1 {
		t.Fatalf("send: %d", n)
	}
	if msgs, err := rc.Do(ctx, "LRANGE", inboxKey(vid1), "0", "-1"); err != nil || len(msgs.Array) != 1 {
		t.Fatalf("the inbox: %v %v", msgs, err)
	}
	if hello, err := resp.Str(rc.Do(ctx, "GET", "live:hello:h1")); err != nil || hello != `{"hello":"h1"}` {
		t.Fatalf("the hello for /chat/init: %q %v", hello, err)
	}
	// The bot's hello holds the visitor while it is out: the list says whose bot, and no agent claims them, its own
	// agent included (one hello a visitor).
	for _, agent := range []string{agentA, agentB} {
		if r, _ := s.Store.Claim(ctx, agent, vid1); r != Taken {
			t.Fatalf("%s after the bot: %s", agent, r)
		}
	}
	listed, err := s.Store.Live(ctx)
	if err != nil {
		t.Fatal(err)
	}
	for _, l := range listed {
		if l.ID == vid1 && l.ClaimedBy != "bot:"+agentA {
			t.Fatalf("the list: %+v", l)
		}
	}
	// No three at a time: the bot's hellos are in no agent's claims.
	if n, _ := rc.Do(ctx, "SCARD", claimsKey(agentA)); n.Int != 1 {
		t.Fatalf("the agent's claims: %d", n.Int)
	}
	if n := botSend(t, rc, agentA, vid1, "h3"); n != -4 {
		t.Fatalf("its own bot's visitor again: %d", n)
	}
	// "Not now" lets the bot's hold go, as an agent's; then nobody greets them.
	if holder, err := s.Store.Dismiss(ctx, vid1); err != nil || holder != "bot:"+agentA {
		t.Fatalf("dismiss: %q %v", holder, err)
	}
	if n := botSend(t, rc, agentA, vid1, "h3"); n != -3 {
		t.Fatalf("said not now: %d", n)
	}
	// One bot's hello a visitor a day, past the hello's own 15 minutes.
	if _, err := rc.Do(ctx, "DEL", dismissedKey(vid1), "live:said:"+vid1); err != nil {
		t.Fatal(err)
	}
	if n := botSend(t, rc, agentB, vid1, "h5"); n != -6 {
		t.Fatalf("a second bot's hello: %d", n)
	}
	if ttl, _ := rc.Do(ctx, "TTL", "live:bot:"+vid1); ttl.Int < 86000 {
		t.Fatalf("a bot's hello is remembered a day: %d", ttl.Int)
	}
	// An agent's hello went, and its claim is gone (the tap let it go): one hello a visitor while it runs.
	if _, err := rc.Do(ctx, "SET", "live:said:"+vid2, agentB, "EX", "900"); err != nil {
		t.Fatal(err)
	}
	if ok, err := s.Store.Release(ctx, agentB, vid2); err != nil || !ok {
		t.Fatalf("release: %v %v", ok, err)
	}
	if n := botSend(t, rc, agentA, vid2, "h6"); n != -5 {
		t.Fatalf("after an agent's hello: %d", n)
	}
	if ex, _ := rc.Do(ctx, "EXISTS", "live:bot:"+vid2, claimKey(vid2), "live:hello:h6"); ex.Int != 0 {
		t.Fatal("a refused hello writes nothing")
	}
	// A step the visitor took after the API read them (the quote form opened) refuses the hello, so the API's "not in
	// the middle of the quote form" still holds when it goes (CodeRabbit #282, round 7); the steps it read, it sends.
	fifth := "e2e00000-0000-4000-8000-000000000005"
	if err := s.Store.Beat(ctx, Visit{ID: fifth, Page: "/", Source: "site", Activity: "search:JFK-IST;quote_opened"}); err != nil {
		t.Fatal(err)
	}
	if n := botSend(t, rc, agentA, fifth, "h7", "search:JFK-IST"); n != -7 {
		t.Fatalf("a step since the read: %d", n)
	}
	if ex, _ := rc.Do(ctx, "EXISTS", "live:said:"+fifth, "live:bot:"+fifth, claimKey(fifth), "live:hello:h7"); ex.Int != 0 {
		t.Fatal("a refused hello writes nothing")
	}
	if n := botSend(t, rc, agentA, fifth, "h7", "search:JFK-IST", "quote_opened"); n != 1 {
		t.Fatalf("the steps the API read: %d", n)
	}
}

func poll(t *testing.T, base string, tok string) (int, string) {
	t.Helper()
	req, err := http.NewRequest("GET", base+"/v1/inbox", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("X-Live-Pass", tok)
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = res.Body.Close() }()
	b, _ := io.ReadAll(res.Body)
	return res.StatusCode, string(b)
}

func TestAHelloReachesTheWaitingWidgetAtOnceAndOnce(t *testing.T) {
	s, c, rc := setup(t)
	s.Recheck = time.Hour // only pub/sub can wake it
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	subscribers := func() int64 {
		v, _ := rc.Do(context.Background(), "PUBSUB", "NUMSUB", InboxChannel)
		if len(v.Array) != 2 {
			return -1
		}
		return v.Array[1].Int
	}
	before := subscribers() // a Redis shared with a running bbc-live has its subscriber already
	go s.Hub.Listen(ctx, rc, s.Log)
	ts := httptest.NewServer(s.Handler())
	defer ts.Close()
	if err := s.Store.Beat(context.Background(), Visit{ID: vid1, Page: "/", Source: "site"}); err != nil {
		t.Fatal(err)
	}
	if r, _ := s.Store.Claim(context.Background(), agentA, vid1); r != Claimed {
		t.Fatal(r)
	}
	tok := visitorPass(c, vid1)
	type got struct {
		code int
		body string
		at   time.Time
	}
	done := make(chan got, 1)
	go func() {
		code, body := poll(t, ts.URL, tok)
		done <- got{code, body, time.Now()}
	}()
	for deadline := time.Now().Add(2 * time.Second); s.Hub.Waiting() == 0; {
		if time.Now().After(deadline) {
			t.Fatal("the poll never waited")
		}
		time.Sleep(10 * time.Millisecond)
	}
	for deadline := time.Now().Add(2 * time.Second); ; {
		if before >= 0 && subscribers() == before+1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the hub never subscribed")
		}
		time.Sleep(10 * time.Millisecond)
	}
	sentAt := time.Now()
	if n := send(t, rc, agentA, vid1, example(t)); n != 1 {
		t.Fatal(n)
	}
	r := <-done
	if r.code != http.StatusOK || r.at.Sub(sentAt) > 500*time.Millisecond {
		t.Fatalf("got %d after %s: %s", r.code, r.at.Sub(sentAt), r.body)
	}
	var out struct {
		Messages []map[string]any `json:"messages"`
	}
	if err := json.Unmarshal([]byte(r.body), &out); err != nil || len(out.Messages) != 1 || out.Messages[0]["agent"] != "Ana" ||
		out.Messages[0]["kind"] != "hello" {
		t.Fatalf("delivered %s (%v)", r.body, err)
	}
	if code, _ := poll(t, ts.URL, tok); code != http.StatusNoContent {
		t.Fatalf("delivered twice: %d", code)
	}
}

func TestWithoutPubSubTheRecheckStillDelivers(t *testing.T) {
	s, c, rc := setup(t)
	ts := httptest.NewServer(s.Handler())
	defer ts.Close()
	tok := visitorPass(c, vid1)
	go func() {
		time.Sleep(200 * time.Millisecond)
		if _, err := rc.Do(context.Background(), "RPUSH", inboxKey(vid1), example(t)); err != nil {
			t.Error(err)
		}
	}()
	start := time.Now()
	code, body := poll(t, ts.URL, tok)
	if code != http.StatusOK || time.Since(start) > time.Second {
		t.Fatalf("%d after %s: %s", code, time.Since(start), body)
	}
}

func TestNothingForTheVisitorIsANoContentAfterTheWait(t *testing.T) {
	s, c, _ := setup(t)
	s.PollWait = 300 * time.Millisecond
	ts := httptest.NewServer(s.Handler())
	defer ts.Close()
	start := time.Now()
	if code, _ := poll(t, ts.URL, visitorPass(c, vid1)); code != http.StatusNoContent || time.Since(start) < 250*time.Millisecond {
		t.Fatalf("%d after %s", code, time.Since(start))
	}
}

func TestAMessageThatIsNotJSONNeverReachesTheWidget(t *testing.T) {
	s, c, rc := setup(t)
	s.PollWait = 300 * time.Millisecond
	ts := httptest.NewServer(s.Handler())
	defer ts.Close()
	if _, err := rc.Do(context.Background(), "RPUSH", inboxKey(vid1), "<script>alert(1)</script>"); err != nil {
		t.Fatal(err)
	}
	if code, body := poll(t, ts.URL, visitorPass(c, vid1)); code != http.StatusNoContent {
		t.Fatalf("%d %s", code, body)
	}
}

func TestTooManyWaitsForOneVisitorAreRefused(t *testing.T) {
	h := NewHub()
	var dones []func()
	for i := 0; i < MaxWaitersPerVisitor; i++ {
		_, done, ok := h.Wait(vid1)
		if !ok {
			t.Fatal("refused too early")
		}
		dones = append(dones, done)
	}
	if _, _, ok := h.Wait(vid1); ok {
		t.Fatal("a fourth tab")
	}
	if _, done, ok := h.Wait(vid2); !ok {
		t.Fatal("another visitor")
	} else {
		done()
	}
	for _, d := range dones {
		d()
		d() // twice is harmless
	}
	if h.Waiting() != 0 {
		t.Fatalf("waiting %d", h.Waiting())
	}
}

func TestAHeadDoesNotTakeTheHello(t *testing.T) {
	s, c, rc := setup(t)
	if err := s.Store.Beat(context.Background(), Visit{ID: vid1, Page: "/", Source: "site"}); err != nil {
		t.Fatal(err)
	}
	if r, _ := s.Store.Claim(context.Background(), agentA, vid1); r != Claimed {
		t.Fatal(r)
	}
	if n := send(t, rc, agentA, vid1, example(t)); n != 1 {
		t.Fatal(n)
	}
	h := s.Handler()
	hdr := map[string]string{"X-Live-Pass": visitorPass(c, vid1)}
	if w := do(t, h, "HEAD", "/v1/inbox", hdr, nil); w.Code != http.StatusMethodNotAllowed {
		t.Fatalf("HEAD: %d", w.Code)
	}
	if w := do(t, h, "GET", "/v1/inbox", hdr, nil); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"kind":"hello"`) {
		t.Fatalf("the hello is still there for the GET: %d %s", w.Code, w.Body.String())
	}
}

func TestOfTwoBeatsAtOnceOneCounts(t *testing.T) {
	s, c, _ := setup(t)
	h := s.Handler()
	hdr := map[string]string{"X-Live-Pass": visitorPass(c, vid1)}
	var counted, tooSoon atomic.Int64
	var wg sync.WaitGroup
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			switch w := do(t, h, "POST", "/v1/beat", hdr, map[string]any{"page": "/"}); w.Code {
			case http.StatusOK:
				counted.Add(1)
			case http.StatusAccepted:
				tooSoon.Add(1)
			}
		}()
	}
	wg.Wait()
	if counted.Load() != 1 || tooSoon.Load() != 19 {
		t.Fatalf("counted %d, too soon %d", counted.Load(), tooSoon.Load())
	}
	c.add(6)
	if w := do(t, h, "POST", "/v1/beat", hdr, map[string]any{"page": "/"}); w.Code != http.StatusOK {
		t.Fatalf("after the gap: %d", w.Code)
	}
}

func TestCORSOnlyForTheListedOrigins(t *testing.T) {
	s, _, _ := setup(t)
	h := s.Handler()
	w := do(t, h, "OPTIONS", "/v1/beat", map[string]string{"Origin": "https://www.example-site.test",
		"Access-Control-Request-Method": "POST"}, nil)
	if w.Code != http.StatusNoContent || w.Header().Get("Access-Control-Allow-Origin") != "https://www.example-site.test" {
		t.Fatalf("preflight: %d %v", w.Code, w.Header())
	}
	allowed := map[string]bool{}
	for _, h := range strings.Split(w.Header().Get("Access-Control-Allow-Headers"), ",") {
		allowed[strings.ToLower(strings.TrimSpace(h))] = true
	}
	if !allowed["x-live-pass"] || !allowed["authorization"] || !allowed["content-type"] || allowed["x-visitor-token"] {
		t.Fatalf("the headers a browser may send: %q", w.Header().Get("Access-Control-Allow-Headers"))
	}
	w = do(t, h, "OPTIONS", "/v1/beat", map[string]string{"Origin": "https://evil.test"}, nil)
	if w.Header().Get("Access-Control-Allow-Origin") != "" {
		t.Fatal("an unlisted origin got CORS")
	}
}

func TestHealthSaysWhatItKnows(t *testing.T) {
	s, c, _ := setup(t)
	// Without a token, or with one of a role that is not management: up or not, and nothing else.
	for _, headers := range []map[string]string{
		nil,
		{"Authorization": "Bearer not-a-token"},
		{"Authorization": "Bearer " + agentToken(c, "u-sales", "sales", "sales")},
		{"Authorization": "Bearer " + agentToken(c, "u-sup", "supervisor", "all")},
	} {
		w := do(t, s.Handler(), "GET", "/health", headers, nil)
		out := decode(t, w)
		if w.Code != http.StatusOK || out["ok"] != true || out["redis"] != true || len(out) != 2 {
			t.Fatalf("the public answer is ok and redis alone: %d %v", w.Code, out)
		}
	}
	w := do(t, s.Handler(), "GET", "/health",
		map[string]string{"Authorization": "Bearer " + agentToken(c, "u-owner", "owner", "all")}, nil)
	out := decode(t, w)
	if w.Code != http.StatusOK || out["redis"] != true || out["configured"].(map[string]any)["live_token"] != true {
		t.Fatalf("%d %v", w.Code, out)
	}
	if _, ok := out["counters"].(map[string]any)["greeters_failed"]; !ok {
		t.Errorf("rule 2: a read of the list not noted for the agent-first test is counted: %v", out["counters"])
	}
}
