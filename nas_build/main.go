package main

import (
	"bytes"
	"context"
	"embed"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

//go:embed index.html
var embeddedUI embed.FS

const (
	defaultDataDir     = "/etc/singbox-nas"
	defaultAppCorePath = "/app/sing-box"
	defaultRulesDir    = "/app/rules"
	defaultListenAddr  = ":9595"
	defaultUpstream    = "http://192.168.123.2:7890"
	slimBuildTags      = "with_gvisor,with_quic,with_clash_api"
)

type NodeItem struct {
	ID       string            `json:"id"`
	Name     string            `json:"name"`
	Protocol string            `json:"protocol"`
	Server   string            `json:"server"`
	Port     int               `json:"port"`
	RawURI   string            `json:"raw_uri"`
	Latency  int               `json:"latency"`
	Extra    map[string]string `json:"extra,omitempty"`
}

type AppConfig struct {
	Mode             string     `json:"mode"`
	TunEnable        bool       `json:"tun_enable"`
	TunAlias         *bool      `json:"tun,omitempty"`
	LanOnly          bool       `json:"lan_only"`
	DnsPort          int        `json:"dns_port"`
	MixedPort        int        `json:"mixed_port"`
	ClashPort        int        `json:"clash_port"`
	UpstreamProxy    string     `json:"upstream_proxy"`
	DnsStrategy      string     `json:"dns_strategy"`
	LastCoreVer      string     `json:"last_core_ver"`
	AutoUpgrade      bool       `json:"auto_upgrade"`
	AutoUpgradeHours int        `json:"auto_upgrade_hours"`
	ActiveNodeID     string     `json:"active_node_id"`
	Nodes            []NodeItem `json:"nodes"`
}

type UpgradeState struct {
	Running    bool   `json:"running"`
	Stage      string `json:"stage"`
	CurrentVer string `json:"current_ver"`
	LatestVer  string `json:"latest_ver"`
	LastCheck  string `json:"last_check"`
	LastError  string `json:"last_error"`
	LogTail    string `json:"log_tail"`
}

type CoreManager struct {
	mu           sync.Mutex
	dataDir      string
	cfg          AppConfig
	cmd          *exec.Cmd
	running      bool
	lastError    string
	dnsSkipped   bool
	logs         []string
	upgradeState UpgradeState
}

func defaultConfig() AppConfig {
	return AppConfig{
		Mode:             "rule",
		TunEnable:        false,
		LanOnly:          true,
		DnsPort:          53,
		MixedPort:        2080,
		ClashPort:        9090,
		UpstreamProxy:    defaultUpstream,
		DnsStrategy:      "ipv4_only",
		LastCoreVer:      "",
		AutoUpgrade:      true,
		AutoUpgradeHours: 168,
		Nodes:            []NodeItem{},
	}
}

func newCoreManager(dataDir string) *CoreManager {
	cm := &CoreManager{
		dataDir: dataDir,
		cfg:     defaultConfig(),
		logs:    make([]string, 0, 200),
		upgradeState: UpgradeState{
			Stage: "idle",
		},
	}
	cm.ensureDirectories()
	cm.loadConfig()
	cm.seedPersistentCore()
	return cm
}

func (cm *CoreManager) addLog(line string) {
	ts := time.Now().Format("15:04:05")
	entry := fmt.Sprintf("[%s] %s", ts, line)
	cm.mu.Lock()
	defer cm.mu.Unlock()
	cm.logs = append(cm.logs, entry)
	if len(cm.logs) > 200 {
		cm.logs = cm.logs[len(cm.logs)-200:]
	}
}

func (cm *CoreManager) ensureDirectories() {
	_ = os.MkdirAll(cm.dataDir, 0o755)
	_ = os.MkdirAll(filepath.Join(cm.dataDir, "bin"), 0o755)
	_ = os.MkdirAll(filepath.Join(cm.dataDir, "rules"), 0o755)
}

func (cm *CoreManager) coreBinPath() string {
	persistBin := filepath.Join(cm.dataDir, "bin", "sing-box")
	if info, err := os.Stat(persistBin); err == nil && !info.IsDir() {
		return persistBin
	}
	return defaultAppCorePath
}

func (cm *CoreManager) seedPersistentCore() {
	persistBin := filepath.Join(cm.dataDir, "bin", "sing-box")
	if _, err := os.Stat(persistBin); err == nil {
		return
	}
	src, err := os.Open(defaultAppCorePath)
	if err != nil {
		return
	}
	defer src.Close()
	tmp := persistBin + ".tmp"
	dst, err := os.OpenFile(tmp, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o755)
	if err != nil {
		return
	}
	if _, err := io.Copy(dst, src); err != nil {
		_ = dst.Close()
		_ = os.Remove(tmp)
		return
	}
	_ = dst.Close()
	_ = os.Rename(tmp, persistBin)
}

func (cm *CoreManager) loadConfig() {
	cfgPath := filepath.Join(cm.dataDir, "config.json")
	raw, err := os.ReadFile(cfgPath)
	if err != nil {
		_ = cm.saveConfigLocked()
		return
	}
	var loaded AppConfig
	if err := json.Unmarshal(raw, &loaded); err != nil {
		cm.addLog("config.json parse error, keeping defaults: " + err.Error())
		return
	}
	if loaded.Mode == "" {
		loaded.Mode = "rule"
	}
	if loaded.MixedPort == 0 {
		loaded.MixedPort = 2080
	}
	if loaded.ClashPort == 0 {
		loaded.ClashPort = 9090
	}
	if loaded.DnsPort == 0 {
		loaded.DnsPort = 53
	}
	if loaded.UpstreamProxy == "" {
		loaded.UpstreamProxy = defaultUpstream
	}
	if loaded.AutoUpgradeHours <= 0 {
		loaded.AutoUpgradeHours = 168
	}
	if loaded.TunAlias != nil && !loaded.TunEnable {
		loaded.TunEnable = *loaded.TunAlias
	}
	loaded.DnsStrategy = "ipv4_only"
	if loaded.Nodes == nil {
		loaded.Nodes = []NodeItem{}
	}
	cm.cfg = loaded
}

func (cm *CoreManager) saveConfigLocked() error {
	cm.cfg.DnsStrategy = "ipv4_only"
	val := cm.cfg.TunEnable
	cm.cfg.TunAlias = &val
	cfgPath := filepath.Join(cm.dataDir, "config.json")
	data, err := json.MarshalIndent(cm.cfg, "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')
	tmp := cfgPath + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, cfgPath)
}

func tuneHostKernel() {
	writes := []struct {
		path string
		val  string
	}{
		{"/proc/sys/net/ipv4/ip_forward", "1"},
		{"/proc/sys/net/ipv4/conf/all/rp_filter", "0"},
		{"/proc/sys/net/ipv4/conf/default/rp_filter", "0"},
		{"/proc/sys/net/ipv4/conf/ovs_eth0/rp_filter", "0"},
		{"/proc/sys/net/ipv4/conf/eth0/rp_filter", "0"},
	}
	for _, w := range writes {
		_ = os.WriteFile(w.path, []byte(w.val), 0o644)
	}
}

func isUDPPortAvailable(port int) bool {
	addr := fmt.Sprintf("0.0.0.0:%d", port)
	pc, err := net.ListenPacket("udp4", addr)
	if err != nil {
		return false
	}
	_ = pc.Close()
	return true
}

func (cm *CoreManager) resolveRulePath(name string) string {
	hostRule := filepath.Join(cm.dataDir, "rules", name)
	if info, err := os.Stat(hostRule); err == nil && info.Size() > 64 {
		return hostRule
	}
	return filepath.Join(defaultRulesDir, name)
}

func (cm *CoreManager) findActiveNodeLocked() *NodeItem {
	for i := range cm.cfg.Nodes {
		if cm.cfg.Nodes[i].ID == cm.cfg.ActiveNodeID {
			return &cm.cfg.Nodes[i]
		}
	}
	if len(cm.cfg.Nodes) > 0 {
		cm.cfg.ActiveNodeID = cm.cfg.Nodes[0].ID
		return &cm.cfg.Nodes[0]
	}
	return nil
}

func buildOutboundFromNode(node *NodeItem) (map[string]any, error) {
	if node == nil {
		return nil, errors.New("no node selected")
	}
	u, err := url.Parse(strings.TrimSpace(node.RawURI))
	if err != nil && node.Protocol != "vmess" {
		return nil, err
	}
	switch node.Protocol {
	case "hysteria2", "hy2":
		q := u.Query()
		pw := urlUsername(u)
		out := map[string]any{
			"type":        "hysteria2",
			"tag":         "proxy",
			"server":      node.Server,
			"server_port": node.Port,
			"password":    pw,
			"tls": map[string]any{
				"enabled":     true,
				"server_name": firstNonEmpty(q.Get("sni"), node.Server),
				"insecure":    q.Get("insecure") == "1" || q.Get("allowInsecure") == "1",
			},
		}
		if obfs := q.Get("obfs"); obfs != "" {
			out["obfs"] = map[string]any{
				"type":     obfs,
				"password": q.Get("obfs-password"),
			}
		}
		if up := parseIntDefault(q.Get("upmbps"), 0); up > 0 {
			out["up_mbps"] = up
		}
		if down := parseIntDefault(q.Get("downmbps"), 0); down > 0 {
			out["down_mbps"] = down
		}
		return out, nil

	case "vless":
		q := u.Query()
		uuid := urlUsername(u)
		out := map[string]any{
			"type":        "vless",
			"tag":         "proxy",
			"server":      node.Server,
			"server_port": node.Port,
			"uuid":        uuid,
		}
		if flow := q.Get("flow"); flow != "" {
			out["flow"] = flow
		}
		sec := strings.ToLower(q.Get("security"))
		if sec == "tls" || sec == "reality" {
			tlsObj := map[string]any{
				"enabled":     true,
				"server_name": firstNonEmpty(q.Get("sni"), node.Server),
				"insecure":    q.Get("allowInsecure") == "1",
			}
			if fp := q.Get("fp"); fp != "" {
				tlsObj["utls"] = map[string]any{"enabled": true, "fingerprint": fp}
			}
			if sec == "reality" {
				tlsObj["reality"] = map[string]any{
					"enabled":    true,
					"public_key": q.Get("pbk"),
					"short_id":   q.Get("sid"),
				}
			}
			out["tls"] = tlsObj
		}
		applyTransport(out, q.Get("type"), q.Get("path"), q.Get("host"), q.Get("serviceName"))
		return out, nil

	case "trojan":
		q := u.Query()
		out := map[string]any{
			"type":        "trojan",
			"tag":         "proxy",
			"server":      node.Server,
			"server_port": node.Port,
			"password":    urlUsername(u),
			"tls": map[string]any{
				"enabled":     true,
				"server_name": firstNonEmpty(q.Get("sni"), node.Server),
				"insecure":    q.Get("allowInsecure") == "1",
			},
		}
		applyTransport(out, q.Get("type"), q.Get("path"), q.Get("host"), q.Get("serviceName"))
		return out, nil

	case "ss":
		method := node.Extra["method"]
		password := node.Extra["password"]
		return map[string]any{
			"type":        "shadowsocks",
			"tag":         "proxy",
			"server":      node.Server,
			"server_port": node.Port,
			"method":      method,
			"password":    password,
		}, nil

	case "vmess":
		return map[string]any{
			"type":        "vmess",
			"tag":         "proxy",
			"server":      node.Server,
			"server_port": node.Port,
			"uuid":        node.Extra["uuid"],
			"security":    firstNonEmpty(node.Extra["scy"], "auto"),
			"alter_id":    parseIntDefault(node.Extra["aid"], 0),
		}, nil
	}
	return nil, fmt.Errorf("unsupported protocol: %s", node.Protocol)
}

func applyTransport(out map[string]any, netType, path, host, serviceName string) {
	switch strings.ToLower(netType) {
	case "ws":
		tr := map[string]any{
			"type": "ws",
			"path": firstNonEmpty(path, "/"),
		}
		if host != "" {
			tr["headers"] = map[string]any{"Host": host}
		}
		out["transport"] = tr
	case "grpc":
		out["transport"] = map[string]any{
			"type":         "grpc",
			"service_name": serviceName,
		}
	}
}

func (cm *CoreManager) generateSingboxConfigLocked(allowDnsIn bool) (map[string]any, error) {
	node := cm.findActiveNodeLocked()
	proxyOutbound, err := buildOutboundFromNode(node)
	if err != nil {
		return nil, err
	}

	inbounds := []any{
		map[string]any{
			"type":        "mixed",
			"tag":         "mixed-in",
			"listen":      "0.0.0.0",
			"listen_port": cm.cfg.MixedPort,
		},
	}

	if allowDnsIn {
		inbounds = append(inbounds, map[string]any{
			"type":        "direct",
			"tag":         "dns-in",
			"listen":      "0.0.0.0",
			"listen_port": cm.cfg.DnsPort,
		})
	}

	if cm.cfg.TunEnable {
		tunObj := map[string]any{
			"type":           "tun",
			"tag":            "tun-in",
			"interface_name": "tun0",
			"address":        []string{"172.19.0.1/30"},
			"mtu":            1400,
			"auto_route":     true,
			"strict_route":   false,
			"stack":          "mixed",
			"route_exclude_address": []string{
				"10.0.0.0/8",
				"172.16.0.0/12",
				"192.168.0.0/16",
				"127.0.0.0/8",
			},
		}
		inbounds = append(inbounds, tunObj)
	}

	dnsRules := []any{}
	dnsFinal := "dns-proxy"
	switch cm.cfg.Mode {
	case "overseas":
		dnsRules = append(dnsRules, map[string]any{
			"rule_set": "geosite-cn",
			"action":   "reject",
		})
	case "global":
		// Resolve everything through dns-proxy except server_host
	default:
		dnsRules = append(dnsRules, map[string]any{
			"rule_set": "geosite-cn",
			"server":   "dns-direct",
		})
	}

	routeRules := []any{
		map[string]any{"action": "sniff"},
		map[string]any{"protocol": "dns", "action": "hijack-dns"},
		map[string]any{"ip_version": 6, "action": "reject"},
		map[string]any{"ip_is_private": true, "outbound": "direct"},
	}

	if node != nil && node.Server != "" {
		if net.ParseIP(node.Server) != nil {
			routeRules = append(routeRules, map[string]any{
				"ip_cidr":  []string{node.Server + "/32"},
				"outbound": "direct",
			})
		} else {
			routeRules = append(routeRules, map[string]any{
				"domain":   []string{node.Server},
				"outbound": "direct",
			})
		}
	}

	switch cm.cfg.Mode {
	case "global":
		// Private + node server already bypassed; everything else goes final: proxy
	case "overseas":
		routeRules = append(routeRules,
			map[string]any{"rule_set": "geosite-ads", "action": "reject"},
			map[string]any{"rule_set": []string{"geosite-cn", "geoip-cn"}, "action": "reject"},
		)
	default:
		routeRules = append(routeRules,
			map[string]any{"rule_set": "geosite-ads", "action": "reject"},
			map[string]any{"rule_set": []string{"geosite-cn", "geoip-cn"}, "outbound": "direct"},
		)
	}

	ruleSets := []any{
		map[string]any{
			"tag":    "geosite-cn",
			"type":   "local",
			"format": "binary",
			"path":   cm.resolveRulePath("geosite-cn.srs"),
		},
		map[string]any{
			"tag":    "geoip-cn",
			"type":   "local",
			"format": "binary",
			"path":   cm.resolveRulePath("geoip-cn.srs"),
		},
		map[string]any{
			"tag":    "geosite-ads",
			"type":   "local",
			"format": "binary",
			"path":   cm.resolveRulePath("geosite-ads.srs"),
		},
	}

	doc := map[string]any{
		"log": map[string]any{
			"level":     "info",
			"timestamp": true,
		},
		"dns": map[string]any{
			"servers": []any{
				map[string]any{
					"tag":    "dns-direct",
					"type":   "udp",
					"server": "223.5.5.5",
				},
				map[string]any{
					"tag":    "dns-proxy",
					"type":   "https",
					"server": "1.1.1.1",
					"detour": "proxy",
				},
			},
			"rules":    dnsRules,
			"final":    dnsFinal,
			"strategy": "ipv4_only",
		},
		"inbounds": inbounds,
		"outbounds": []any{
			proxyOutbound,
			map[string]any{"type": "direct", "tag": "direct"},
		},
		"route": map[string]any{
			"default_domain_resolver": "dns-direct",
			"auto_detect_interface":   true,
			"rule_set":                ruleSets,
			"rules":                   routeRules,
			"final":                   "proxy",
		},
		"experimental": map[string]any{
			"clash_api": map[string]any{
				"external_controller": fmt.Sprintf("127.0.0.1:%d", cm.cfg.ClashPort),
			},
		},
	}
	return doc, nil
}

func (cm *CoreManager) startCore() error {
	cm.mu.Lock()
	if cm.running && cm.cmd != nil && cm.cmd.Process != nil {
		cm.mu.Unlock()
		return nil
	}

	allowDnsIn := cm.cfg.TunEnable || isUDPPortAvailable(cm.cfg.DnsPort)
	cm.dnsSkipped = !allowDnsIn
	if cm.dnsSkipped {
		cm.addLog(fmt.Sprintf("Port %d in use by existing service; starting in Non-TUN safe mode without DNS hijack", cm.cfg.DnsPort))
	}

	sbCfg, err := cm.generateSingboxConfigLocked(allowDnsIn)
	if err != nil {
		cm.lastError = err.Error()
		cm.mu.Unlock()
		return err
	}

	sbPath := filepath.Join(cm.dataDir, "singbox.json")
	raw, err := json.MarshalIndent(sbCfg, "", "  ")
	if err != nil {
		cm.mu.Unlock()
		return err
	}
	if err := os.WriteFile(sbPath, raw, 0o644); err != nil {
		cm.mu.Unlock()
		return err
	}

	binPath := cm.coreBinPath()
	cm.mu.Unlock()

	checkCmd := exec.Command(binPath, "check", "-c", sbPath)
	if out, err := checkCmd.CombinedOutput(); err != nil {
		errMsg := strings.TrimSpace(string(out))
		cm.mu.Lock()
		cm.lastError = "sing-box check failed: " + errMsg
		cm.mu.Unlock()
		cm.addLog(cm.lastError)
		return errors.New(cm.lastError)
	}

	tuneHostKernel()

	cmd := exec.Command(binPath, "run", "-c", sbPath)
	lw := &logWriter{cm: cm}
	cmd.Stdout = lw
	cmd.Stderr = lw

	if err := cmd.Start(); err != nil {
		cm.mu.Lock()
		cm.lastError = err.Error()
		cm.mu.Unlock()
		return err
	}

	cm.mu.Lock()
	cm.cmd = cmd
	cm.running = true
	cm.lastError = ""
	cm.mu.Unlock()

	cm.addLog("sing-box core started (" + binPath + ")")

	go func(c *exec.Cmd) {
		err := c.Wait()
		cm.mu.Lock()
		if cm.cmd == c {
			cm.running = false
			cm.cmd = nil
			if err != nil {
				cm.lastError = err.Error()
			}
		}
		cm.mu.Unlock()
		if err != nil {
			cm.addLog("sing-box exited: " + err.Error())
		} else {
			cm.addLog("sing-box stopped")
		}
	}(cmd)

	return nil
}

func (cm *CoreManager) stopCore() {
	cm.mu.Lock()
	cmd := cm.cmd
	cm.running = false
	cm.cmd = nil
	cm.mu.Unlock()

	if cmd != nil && cmd.Process != nil {
		_ = cmd.Process.Signal(syscall.SIGTERM)
		time.Sleep(600 * time.Millisecond)
		_ = cmd.Process.Kill()
	}
}

func (cm *CoreManager) restartCore() error {
	cm.stopCore()
	time.Sleep(300 * time.Millisecond)
	return cm.startCore()
}

type logWriter struct {
	cm *CoreManager
}

func (lw *logWriter) Write(p []byte) (int, error) {
	lines := strings.Split(strings.ReplaceAll(string(p), "\r\n", "\n"), "\n")
	for _, line := range lines {
		trimmed := strings.TrimSpace(line)
		if trimmed != "" {
			lw.cm.addLog(trimmed)
		}
	}
	return len(p), nil
}

var verRegexp = regexp.MustCompile(`(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)`)

func normalizeVersion(raw string) string {
	m := verRegexp.FindStringSubmatch(raw)
	if len(m) >= 2 {
		return m[1]
	}
	return ""
}

func compareSemver(a, b string) int {
	pa := parseSemverParts(a)
	pb := parseSemverParts(b)
	for i := 0; i < 3; i++ {
		if pa[i] < pb[i] {
			return -1
		}
		if pa[i] > pb[i] {
			return 1
		}
	}
	return 0
}

func parseSemverParts(v string) [3]int {
	var out [3]int
	clean := normalizeVersion(v)
	base := strings.SplitN(clean, "-", 2)[0]
	parts := strings.Split(base, ".")
	for i := 0; i < 3 && i < len(parts); i++ {
		out[i], _ = strconv.Atoi(parts[i])
	}
	return out
}

func (cm *CoreManager) detectKnownCoreVersion() string {
	binPath := cm.coreBinPath()
	out, err := exec.Command(binPath, "version").CombinedOutput()
	if err == nil {
		if v := normalizeVersion(string(out)); v != "" {
			return v
		}
	}
	cm.mu.Lock()
	defer cm.mu.Unlock()
	if cm.cfg.LastCoreVer != "" {
		return cm.cfg.LastCoreVer
	}
	return "unknown"
}

func (cm *CoreManager) buildProxyHTTPClient(timeout time.Duration) *http.Client {
	cm.mu.Lock()
	running := cm.running
	mixedPort := cm.cfg.MixedPort
	upstream := cm.cfg.UpstreamProxy
	cm.mu.Unlock()

	candidates := []string{}
	if running {
		candidates = append(candidates, fmt.Sprintf("http://127.0.0.1:%d", mixedPort))
	}
	if upstream != "" {
		candidates = append(candidates, upstream)
	}
	for _, rawProxy := range candidates {
		if pu, err := url.Parse(rawProxy); err == nil && pu.Host != "" {
			return &http.Client{
				Timeout: timeout,
				Transport: &http.Transport{
					Proxy: http.ProxyURL(pu),
				},
			}
		}
	}
	return &http.Client{Timeout: timeout}
}

func (cm *CoreManager) fetchLatestSingboxTag() (string, error) {
	client := cm.buildProxyHTTPClient(20 * time.Second)
	req, _ := http.NewRequest(http.MethodGet, "https://api.github.com/repos/SagerNet/sing-box/releases/latest", nil)
	req.Header.Set("Accept", "application/vnd.github+json")
	req.Header.Set("User-Agent", "Hysteria95-NAS/1.0")
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("GitHub API status %d", resp.StatusCode)
	}
	var payload struct {
		TagName string `json:"tag_name"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		return "", err
	}
	if payload.TagName == "" {
		return "", errors.New("empty tag_name")
	}
	return payload.TagName, nil
}

func dockerSocketClient(timeout time.Duration) *http.Client {
	return &http.Client{
		Timeout: timeout,
		Transport: &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				return net.DialTimeout("unix", "/var/run/docker.sock", 5*time.Second)
			},
		},
	}
}

func (cm *CoreManager) discoverHostDataDir(dClient *http.Client) (string, error) {
	hostName, err := os.Hostname()
	if err != nil {
		return "", err
	}
	resp, err := dClient.Get("http://unix/containers/" + hostName + "/json")
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("docker inspect %s returned %d", hostName, resp.StatusCode)
	}
	var info struct {
		Mounts []struct {
			Source      string `json:"Source"`
			Destination string `json:"Destination"`
		} `json:"Mounts"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&info); err != nil {
		return "", err
	}
	for _, m := range info.Mounts {
		if m.Destination == cm.dataDir {
			return m.Source, nil
		}
	}
	return "", errors.New("could not find host mount source for " + cm.dataDir)
}

func (cm *CoreManager) runInAppUpgrade(force bool) {
	cm.mu.Lock()
	if cm.upgradeState.Running {
		cm.mu.Unlock()
		return
	}
	cm.upgradeState = UpgradeState{
		Running:    true,
		Stage:      "checking",
		CurrentVer: cm.detectKnownCoreVersion(),
		LastCheck:  time.Now().Format(time.RFC3339),
	}
	upstream := cm.cfg.UpstreamProxy
	mixedPort := cm.cfg.MixedPort
	wasRunning := cm.running
	cm.mu.Unlock()

	finishErr := func(msg string) {
		cm.mu.Lock()
		cm.upgradeState.Running = false
		cm.upgradeState.Stage = "error"
		cm.upgradeState.LastError = msg
		cm.mu.Unlock()
		cm.addLog("Auto-upgrade error: " + msg)
	}

	tag, err := cm.fetchLatestSingboxTag()
	if err != nil {
		finishErr(err.Error())
		return
	}
	latestVer := normalizeVersion(tag)
	curVer := cm.detectKnownCoreVersion()

	cm.mu.Lock()
	cm.upgradeState.LatestVer = latestVer
	cm.upgradeState.CurrentVer = curVer
	cm.mu.Unlock()

	if !force && curVer != "unknown" && compareSemver(curVer, latestVer) >= 0 {
		cm.mu.Lock()
		cm.upgradeState.Running = false
		cm.upgradeState.Stage = "up_to_date"
		cm.upgradeState.LogTail = "Already running latest sing-box " + curVer
		cm.mu.Unlock()
		return
	}

	if _, err := os.Stat("/var/run/docker.sock"); err != nil {
		finishErr("docker.sock not mounted; run /volume1/docker/hysteria95/upgrade_singbox.py on host")
		return
	}

	dClient := dockerSocketClient(10 * time.Minute)
	hostDataDir, err := cm.discoverHostDataDir(dClient)
	if err != nil {
		finishErr(err.Error())
		return
	}

	proxyToUse := upstream
	if proxyToUse == "" && wasRunning {
		proxyToUse = fmt.Sprintf("http://127.0.0.1:%d", mixedPort)
	}

	cm.mu.Lock()
	cm.upgradeState.Stage = "pulling_builder"
	cm.mu.Unlock()

	pullReq, _ := http.NewRequest(http.MethodPost, "http://unix/images/create?fromImage=golang&tag=alpine", nil)
	if pullResp, err := dClient.Do(pullReq); err == nil {
		_, _ = io.Copy(io.Discard, pullResp.Body)
		_ = pullResp.Body.Close()
	}

	cm.mu.Lock()
	cm.upgradeState.Stage = "compiling_slim"
	cm.mu.Unlock()

	tagWithV := tag
	if !strings.HasPrefix(tagWithV, "v") {
		tagWithV = "v" + latestVer
	}
	srcURL := fmt.Sprintf("https://github.com/SagerNet/sing-box/archive/refs/tags/%s.tar.gz", tagWithV)
	ldflags := fmt.Sprintf("-s -w -X github.com/sagernet/sing-box/constant.Version=%s", latestVer)
	buildShell := fmt.Sprintf(
		"set -euo pipefail; apk add --no-cache curl tar ca-certificates >/dev/null; "+
			"mkdir -p /src; curl -fsSL '%s' -o /tmp/sb.tar.gz; "+
			"tar -xzf /tmp/sb.tar.gz -C /src --strip-components=1; cd /src; "+
			"CGO_ENABLED=0 GOOS=linux GOARCH=amd64 GOTOOLCHAIN=auto "+
			"go build -v -trimpath -tags '%s' -ldflags '%s' -o /out/sing-box.new ./cmd/sing-box; "+
			"chmod +x /out/sing-box.new; /out/sing-box.new version",
		srcURL, slimBuildTags, ldflags,
	)

	createBody := map[string]any{
		"Image": "golang:alpine",
		"Cmd":   []string{"sh", "-c", buildShell},
		"Env": []string{
			"HTTP_PROXY=" + proxyToUse,
			"HTTPS_PROXY=" + proxyToUse,
			"http_proxy=" + proxyToUse,
			"https_proxy=" + proxyToUse,
			"GOPROXY=https://proxy.golang.org,direct",
		},
		"HostConfig": map[string]any{
			"NetworkMode": "host",
			"AutoRemove":  true,
			"Binds":       []string{filepath.Join(hostDataDir, "bin") + ":/out"},
		},
	}
	rawBody, _ := json.Marshal(createBody)
	cResp, err := dClient.Post("http://unix/containers/create", "application/json", bytes.NewReader(rawBody))
	if err != nil {
		finishErr("docker create failed: " + err.Error())
		return
	}
	var cCreated struct {
		ID string `json:"Id"`
	}
	_ = json.NewDecoder(cResp.Body).Decode(&cCreated)
	_ = cResp.Body.Close()
	if cCreated.ID == "" {
		finishErr("docker create returned empty container ID")
		return
	}

	sResp, err := dClient.Post("http://unix/containers/"+cCreated.ID+"/start", "application/json", nil)
	if err != nil {
		finishErr("docker builder start failed: " + err.Error())
		return
	}
	_ = sResp.Body.Close()

	wResp, err := dClient.Post("http://unix/containers/"+cCreated.ID+"/wait", "application/json", nil)
	if err != nil {
		finishErr("docker builder wait failed: " + err.Error())
		return
	}
	var waitOut struct {
		StatusCode int `json:"StatusCode"`
	}
	_ = json.NewDecoder(wResp.Body).Decode(&waitOut)
	_ = wResp.Body.Close()
	if waitOut.StatusCode != 0 {
		finishErr(fmt.Sprintf("slim compile exited with status %d", waitOut.StatusCode))
		return
	}

	newBin := filepath.Join(cm.dataDir, "bin", "sing-box.new")
	curBin := filepath.Join(cm.dataDir, "bin", "sing-box")
	bakBin := filepath.Join(cm.dataDir, "bin", "sing-box.bak")
	info, err := os.Stat(newBin)
	if err != nil || info.Size() < 4*1024*1024 {
		finishErr("compiled sing-box.new missing or too small")
		return
	}

	cm.mu.Lock()
	cm.upgradeState.Stage = "hot_swapping"
	cm.mu.Unlock()

	if wasRunning {
		cm.stopCore()
	}
	if _, err := os.Stat(curBin); err == nil {
		_ = copyFile(curBin, bakBin, 0o755)
	}
	if err := os.Rename(newBin, curBin); err != nil {
		finishErr("atomic swap failed: " + err.Error())
		return
	}
	_ = os.Chmod(curBin, 0o755)

	cm.mu.Lock()
	cm.cfg.LastCoreVer = latestVer
	_ = cm.saveConfigLocked()
	cm.mu.Unlock()

	if wasRunning {
		if err := cm.startCore(); err != nil {
			_ = copyFile(bakBin, curBin, 0o755)
			_ = cm.startCore()
			finishErr("new core failed health check, rolled back: " + err.Error())
			return
		}
	}

	cm.mu.Lock()
	cm.upgradeState.Running = false
	cm.upgradeState.Stage = "done"
	cm.upgradeState.CurrentVer = latestVer
	cm.upgradeState.LogTail = fmt.Sprintf("Upgraded sing-box to %s (%.2f MB)", latestVer, float64(info.Size())/(1024.0*1024.0))
	cm.mu.Unlock()
	cm.addLog(cm.upgradeState.LogTail)
}

func copyFile(src, dst string, mode os.FileMode) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(dst, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, mode)
	if err != nil {
		return err
	}
	defer out.Close()
	_, err = io.Copy(out, in)
	return err
}

func parseNodeURIs(rawText string) []NodeItem {
	text := strings.TrimSpace(rawText)
	if text == "" {
		return nil
	}
	if !strings.Contains(text, "://") {
		if decoded, err := decodeBase64Flexible(text); err == nil && strings.Contains(decoded, "://") {
			text = decoded
		}
	}
	lines := strings.Split(strings.ReplaceAll(text, "\r\n", "\n"), "\n")
	out := []NodeItem{}
	for idx, line := range lines {
		line = strings.TrimSpace(line)
		if line == "" || !strings.Contains(line, "://") {
			continue
		}
		if item, ok := parseSingleURI(line, idx); ok {
			out = append(out, item)
		}
	}
	return out
}

func parseSingleURI(raw string, idx int) (NodeItem, bool) {
	lower := strings.ToLower(raw)
	if strings.HasPrefix(lower, "vmess://") {
		b64 := strings.TrimSpace(raw[len("vmess://"):])
		decoded, err := decodeBase64Flexible(b64)
		if err != nil {
			return NodeItem{}, false
		}
		var vm map[string]any
		if err := json.Unmarshal([]byte(decoded), &vm); err != nil {
			return NodeItem{}, false
		}
		server := fmt.Sprint(vm["add"])
		port := parseIntDefault(fmt.Sprint(vm["port"]), 443)
		name := firstNonEmpty(fmt.Sprint(vm["ps"]), fmt.Sprintf("vmess-%d", idx+1))
		return NodeItem{
			ID:       fmt.Sprintf("n-%d-%d", time.Now().UnixNano(), idx),
			Name:     name,
			Protocol: "vmess",
			Server:   server,
			Port:     port,
			RawURI:   raw,
			Extra: map[string]string{
				"uuid": fmt.Sprint(vm["id"]),
				"aid":  fmt.Sprint(vm["aid"]),
				"scy":  firstNonEmpty(fmt.Sprint(vm["scy"]), "auto"),
			},
		}, server != ""
	}

	u, err := url.Parse(raw)
	if err != nil {
		return NodeItem{}, false
	}
	scheme := strings.ToLower(u.Scheme)
	name := u.Fragment
	if dec, err := url.QueryUnescape(name); err == nil && dec != "" {
		name = dec
	}

	if scheme == "ss" {
		host := u.Hostname()
		port := parseIntDefault(u.Port(), 0)
		method, password := "", ""
		if u.User != nil {
			userRaw := u.User.Username()
			if dec, err := decodeBase64Flexible(userRaw); err == nil && strings.Contains(dec, ":") {
				parts := strings.SplitN(dec, ":", 2)
				method, password = parts[0], parts[1]
			} else if pw, ok := u.User.Password(); ok {
				method, password = userRaw, pw
			}
		} else {
			rawBody := strings.SplitN(raw[len("ss://"):], "#", 2)[0]
			if dec, err := decodeBase64Flexible(rawBody); err == nil {
				if atIdx := strings.LastIndex(dec, "@"); atIdx > 0 {
					creds := strings.SplitN(dec[:atIdx], ":", 2)
					hp := strings.SplitN(dec[atIdx+1:], ":", 2)
					if len(creds) == 2 && len(hp) == 2 {
						method, password = creds[0], creds[1]
						host = hp[0]
						port = parseIntDefault(hp[1], 8388)
					}
				}
			}
		}
		if host == "" || port == 0 {
			return NodeItem{}, false
		}
		return NodeItem{
			ID:       fmt.Sprintf("n-%d-%d", time.Now().UnixNano(), idx),
			Name:     firstNonEmpty(name, host),
			Protocol: "ss",
			Server:   host,
			Port:     port,
			RawURI:   raw,
			Extra:    map[string]string{"method": method, "password": password},
		}, true
	}

	host := u.Hostname()
	port := parseIntDefault(u.Port(), 443)
	if host == "" {
		return NodeItem{}, false
	}
	return NodeItem{
		ID:       fmt.Sprintf("n-%d-%d", time.Now().UnixNano(), idx),
		Name:     firstNonEmpty(name, host),
		Protocol: scheme,
		Server:   host,
		Port:     port,
		RawURI:   raw,
	}, true
}

func decodeBase64Flexible(s string) (string, error) {
	s = strings.TrimSpace(s)
	s = strings.ReplaceAll(s, "-", "+")
	s = strings.ReplaceAll(s, "_", "/")
	if m := len(s) % 4; m != 0 {
		s += strings.Repeat("=", 4-m)
	}
	b, err := base64.StdEncoding.DecodeString(s)
	return string(b), err
}

func parseIntDefault(s string, def int) int {
	v, err := strconv.Atoi(strings.TrimSpace(s))
	if err != nil {
		return def
	}
	return v
}

func urlUsername(u *url.URL) string {
	if u == nil || u.User == nil {
		return ""
	}
	return u.User.Username()
}

func firstNonEmpty(values ...string) string {
	for _, v := range values {
		if strings.TrimSpace(v) != "" && v != "<nil>" {
			return v
		}
	}
	return ""
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func main() {
	dataDir := os.Getenv("HYSTERIA95_DATA_DIR")
	if dataDir == "" {
		dataDir = defaultDataDir
	}
	cm := newCoreManager(dataDir)

	if len(cm.cfg.Nodes) > 0 {
		_ = cm.startCore()
	}

	go func() {
		ticker := time.NewTicker(12 * time.Hour)
		defer ticker.Stop()
		for range ticker.C {
			cm.mu.Lock()
			enabled := cm.cfg.AutoUpgrade
			cm.mu.Unlock()
			if enabled {
				cm.runInAppUpgrade(false)
			}
		}
	}()

	mux := http.NewServeMux()

	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/" {
			http.NotFound(w, r)
			return
		}
		data, err := embeddedUI.ReadFile("index.html")
		if err != nil {
			http.Error(w, "UI missing", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		_, _ = w.Write(data)
	})

	mux.HandleFunc("/api/status", func(w http.ResponseWriter, r *http.Request) {
		cm.mu.Lock()
		cfg := cm.cfg
		running := cm.running
		lastErr := cm.lastError
		dnsSkipped := cm.dnsSkipped
		logs := append([]string{}, cm.logs...)
		upg := cm.upgradeState
		cm.mu.Unlock()
		upg.CurrentVer = cm.detectKnownCoreVersion()
		writeJSON(w, http.StatusOK, map[string]any{
			"running":     running,
			"last_error":  lastErr,
			"dns_skipped": dnsSkipped,
			"core_ver":    upg.CurrentVer,
			"config":      cfg,
			"logs":        logs,
			"upgrade":     upg,
		})
	})

	mux.HandleFunc("/api/config", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "method not allowed"})
			return
		}
		var patch struct {
			Mode          string `json:"mode"`
			TunEnable     *bool  `json:"tun_enable"`
			LanOnly       *bool  `json:"lan_only"`
			UpstreamProxy string `json:"upstream_proxy"`
			ActiveNodeID  string `json:"active_node_id"`
			AutoUpgrade   *bool  `json:"auto_upgrade"`
		}
		if err := json.NewDecoder(r.Body).Decode(&patch); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
			return
		}
		cm.mu.Lock()
		if patch.Mode == "rule" || patch.Mode == "global" || patch.Mode == "overseas" {
			cm.cfg.Mode = patch.Mode
		}
		if patch.TunEnable != nil {
			cm.cfg.TunEnable = *patch.TunEnable
		}
		if patch.LanOnly != nil {
			cm.cfg.LanOnly = *patch.LanOnly
		}
		if patch.AutoUpgrade != nil {
			cm.cfg.AutoUpgrade = *patch.AutoUpgrade
		}
		if strings.TrimSpace(patch.UpstreamProxy) != "" {
			cm.cfg.UpstreamProxy = strings.TrimSpace(patch.UpstreamProxy)
		}
		if patch.ActiveNodeID != "" {
			cm.cfg.ActiveNodeID = patch.ActiveNodeID
		}
		wasRunning := cm.running
		_ = cm.saveConfigLocked()
		cm.mu.Unlock()

		if wasRunning {
			if err := cm.restartCore(); err != nil {
				writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
				return
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})

	mux.HandleFunc("/api/nodes/import", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "method not allowed"})
			return
		}
		var body struct {
			Text    string `json:"text"`
			Replace bool   `json:"replace"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
			return
		}
		parsed := parseNodeURIs(body.Text)
		if len(parsed) == 0 {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "no valid nodes found"})
			return
		}
		cm.mu.Lock()
		if body.Replace {
			cm.cfg.Nodes = parsed
		} else {
			cm.cfg.Nodes = append(cm.cfg.Nodes, parsed...)
		}
		if cm.cfg.ActiveNodeID == "" || body.Replace {
			cm.cfg.ActiveNodeID = parsed[0].ID
		}
		_ = cm.saveConfigLocked()
		cm.mu.Unlock()
		writeJSON(w, http.StatusOK, map[string]any{"imported": len(parsed)})
	})

	mux.HandleFunc("/api/core/start", func(w http.ResponseWriter, r *http.Request) {
		if err := cm.startCore(); err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})

	mux.HandleFunc("/api/core/stop", func(w http.ResponseWriter, r *http.Request) {
		cm.stopCore()
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	})

	mux.HandleFunc("/api/telemetry", func(w http.ResponseWriter, r *http.Request) {
		cm.mu.Lock()
		clashPort := cm.cfg.ClashPort
		running := cm.running
		cm.mu.Unlock()
		if !running {
			writeJSON(w, http.StatusOK, map[string]any{"connections": 0, "up": 0, "down": 0, "mem_mb": 0})
			return
		}
		client := &http.Client{Timeout: 1500 * time.Millisecond}
		var conns struct {
			Connections []any `json:"connections"`
			UploadTotal int64 `json:"uploadTotal"`
			DownloadTotal int64 `json:"downloadTotal"`
			Memory      int64 `json:"memory"`
		}
		if resp, err := client.Get(fmt.Sprintf("http://127.0.0.1:%d/connections", clashPort)); err == nil {
			_ = json.NewDecoder(resp.Body).Decode(&conns)
			_ = resp.Body.Close()
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"connections": len(conns.Connections),
			"up":          conns.UploadTotal,
			"down":        conns.DownloadTotal,
			"mem_mb":      float64(conns.Memory) / (1024.0 * 1024.0),
		})
	})

	mux.HandleFunc("/api/test-nodes", func(w http.ResponseWriter, r *http.Request) {
		cm.mu.Lock()
		nodes := append([]NodeItem{}, cm.cfg.Nodes...)
		cm.mu.Unlock()
		for i := range nodes {
			start := time.Now()
			addr := net.JoinHostPort(nodes[i].Server, strconv.Itoa(nodes[i].Port))
			conn, err := net.DialTimeout("tcp", addr, 2500*time.Millisecond)
			if err != nil {
				nodes[i].Latency = -1
			} else {
				_ = conn.Close()
				nodes[i].Latency = int(time.Since(start).Milliseconds())
			}
		}
		cm.mu.Lock()
		cm.cfg.Nodes = nodes
		_ = cm.saveConfigLocked()
		cm.mu.Unlock()
		writeJSON(w, http.StatusOK, map[string]any{"nodes": nodes})
	})

	mux.HandleFunc("/api/diag", func(w http.ResponseWriter, r *http.Request) {
		directClient := &http.Client{Timeout: 4 * time.Second}
		proxyClient := cm.buildProxyHTTPClient(5 * time.Second)
		checkURL := func(c *http.Client, target string) string {
			t0 := time.Now()
			resp, err := c.Get(target)
			if err != nil {
				return "FAIL: " + err.Error()
			}
			_ = resp.Body.Close()
			return fmt.Sprintf("OK (%d, %dms)", resp.StatusCode, time.Since(t0).Milliseconds())
		}
		writeJSON(w, http.StatusOK, map[string]string{
			"cn_direct": checkURL(directClient, "https://www.baidu.com"),
			"global_proxy": checkURL(proxyClient, "https://www.google.com/generate_204"),
		})
	})

	mux.HandleFunc("/api/upgrade/check", func(w http.ResponseWriter, r *http.Request) {
		cur := cm.detectKnownCoreVersion()
		tag, err := cm.fetchLatestSingboxTag()
		if err != nil {
			writeJSON(w, http.StatusBadGateway, map[string]string{"error": err.Error(), "current": cur})
			return
		}
		latest := normalizeVersion(tag)
		writeJSON(w, http.StatusOK, map[string]any{
			"current":        cur,
			"latest":         latest,
			"needs_upgrade":  cur == "unknown" || compareSemver(cur, latest) < 0,
		})
	})

	mux.HandleFunc("/api/upgrade/run", func(w http.ResponseWriter, r *http.Request) {
		force := r.URL.Query().Get("force") == "1"
		go cm.runInAppUpgrade(force)
		writeJSON(w, http.StatusAccepted, map[string]any{"started": true})
	})

	srv := &http.Server{
		Addr:    defaultListenAddr,
		Handler: mux,
	}

	go func() {
		sigCh := make(chan os.Signal, 1)
		signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
		<-sigCh
		cm.stopCore()
		_ = srv.Shutdown(context.Background())
	}()

	cm.addLog("Hysteria95-NAS control panel listening on " + defaultListenAddr)
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		fmt.Fprintf(os.Stderr, "Server error: %v\n", err)
		os.Exit(1)
	}
}
