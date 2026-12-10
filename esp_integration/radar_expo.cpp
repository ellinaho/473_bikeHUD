#include "radar.h"
#include "ble.h"
#include <string.h>
#include <math.h>
#include <algorithm>

// ==============================================================================
// 473_bikeHUD HARDWARE TOGGLES
// USE_BRIDGE: the radar is plugged into a computer (Pi Zero W or laptop) over USB,
//   and bridge.py on that computer relays it to the ESP32: radar frames go to the ESP,
//   and the ESP's config commands go back to the radar.
//   Comment it out only if the radar is wired straight to the ESP32's UART pins.
// BRIDGE_OVER_PI_UART: the bridge computer is the Pi Zero W, wired to the ESP32's
//   UART on J2 (IO26 = ESP RX <- Pi TX, IO25 = ESP TX -> Pi RX, GND to GND).
//   Comment it out to bridge from a laptop over the ESP32's USB cable instead.
#define USE_BRIDGE
#define BRIDGE_OVER_PI_UART
// ==============================================================================

#define BRIDGE_BAUD   921600   // must match ESP_BAUD in bridge.py
#define PI_UART_RX    26       // J2 pin 8, from Pi GPIO14 (TX)
#define PI_UART_TX    25       // J2 pin 7, to Pi GPIO15 (RX)

#ifdef BRIDGE_OVER_PI_UART
#define BRIDGE Serial2         // hardware UART2 on IO26/IO25; USB Serial stays free for debug logs
#else
#define BRIDGE Serial          // USB serial to the laptop
#endif

// --- ESP32 Hardware Pins (Used only when PCB arrives) ---
#define RADAR_CLI_RX  16  
#define RADAR_CLI_TX  17  
#define RADAR_DATA_RX 19  
#define RADAR_DATA_TX 18  
#define LED_PIN       2

// EXPO config: people walking (or running) up to the radar, 5 Hz frames.
// Chirp: 47 us idle + 33 us ramp, 128 ADC samples at 5209 ksps (24.6 us), 3 TX, 64 loops/frame.
//   max speed     = wavelength / (4 * 3 * 80 us)  ~ +-5.1 m/s  (very slow walk up to a run)
//   speed resol.  = 2 * 5.1 / 64 loops           ~ 0.16 m/s
//   max range     = 5209 ksps * c / (2 * 70 MHz/us) ~ 11 m, range resolution ~ 8.7 cm
//   transmit time ~ 32 ms per second (about the same heat as the old config)
// (Old config: 359 us idle, 256 samples, 32 loops -> max speed only ~1 m/s, so a normal walk
//  at ~1.4 m/s wrapped around and read as moving AWAY.)
// cfarFovCfg below: range 0-8.92 m, speed -5..5 m/s.
static const char* RADAR_CONFIG_COMMANDS[] = {
    "sensorStop", "flushCfg", "dfeDataOutputMode 1", "channelCfg 15 7 0",
    "adcCfg 2 1", "adcbufCfg -1 0 1 1 1",
    "profileCfg 0 60 47 7 33 0 0 70 1 128 5209 0 0 158",
    "chirpCfg 0 0 0 0 0 0 0 1", "chirpCfg 1 1 0 0 0 0 0 2", "chirpCfg 2 2 0 0 0 0 0 4",
    "frameCfg 0 2 64 0 200 1 0", "lowPower 0 0", "guiMonitor -1 1 1 0 0 0 1",
    "cfarCfg -1 0 2 8 4 3 0 10 1", "cfarCfg -1 1 0 4 2 3 1 10 1",
    "multiObjBeamForming -1 1 0.5", "clutterRemoval -1 0",
    "calibDcRangeSig -1 0 -5 8 256", "extendedMaxVelocity -1 0",
    "lvdsStreamCfg -1 0 0 0",
    "compRangeBiasAndRxChanPhase 0.0 1 0 -1 0 1 0 -1 0 1 0 -1 0 1 0 -1 0 1 0 -1 0 1 0 -1 0",
    "measureRangeBiasAndRxChanPhase 0 1.5 0.2",
    "CQRxSatMonitor 0 3 5 121 0", "CQSigImgMonitor 0 127 4",
    "analogMonitor 0 0", "aoaFovCfg -1 -90 90 -90 90",
    "cfarFovCfg -1 0 0 8.92", "cfarFovCfg -1 1 -5.0 5.0",
    "calibData 0 0 0", "sensorStart"
};

static const size_t NUM_CONFIG_COMMANDS = sizeof(RADAR_CONFIG_COMMANDS) / sizeof(RADAR_CONFIG_COMMANDS[0]);

#define HEADER_SIZE 40
#define TLV_HEADER_SIZE 8
#define MAX_PACKET_SIZE 8192
#define TLV_TYPE_POINT_CLOUD 1

// --- detection parameters (EXPO demo) ---
// Everything the radar sees between MIN_DIST_M and MAX_DIST_M (straight-line distance) counts,
// at any angle (no lane). Several targets are tracked at once and the HUD shows the confirmed
// one that is closing in FASTEST. Someone walking past sideways barely closes in, so they
// don't confirm as a threat.
// [TUNE] MIN_DIST_M: nobody gets closer than ~1.5 ft (0.46 m); anything nearer is the radar's own
//                    reflection or clutter.
// [TUNE] MAX_DIST_M: people start walking / running / lunging in from within ~5 m.
#define MIN_DIST_M         0.35f
#define MAX_DIST_M         5.5f
// Left/right as mounted: -1 swaps the radar's left and right (it's mounted so a car on the left
// read as right), so the angle sent to the HUD matches the rider's left/right. 1 = as the radar reports.
#define RADAR_X_SIGN       -1.0f
#define MIN_APPROACH_VEL_MS -0.3f   // cluster average velocity below this = approaching

// --- approach filter: only alert on a person/target that keeps closing in ("simulated car") ---
// The radar runs at 5 Hz (frameCfg ... 200 ms), so 1 frame = 200 ms. (Was 10 Hz; halving the
// frame rate halves the chirps and processing per second, so the radar board runs cooler.)
// A single radar point is unreliable for direction: when someone walks AWAY, their swinging
// arms/legs still produce some points moving toward the radar, and the closest point hops
// between body parts. So each frame we group the moving points into clusters (one per person)
// and use each cluster's MEDIAN distance and AVERAGE velocity instead.
// Radar on the move (carried by a runner / on the bike): everything static now shows a Doppler
// velocity too, because the radar itself is moving away from it. Each frame we estimate that
// "background" speed from the point cloud (most points are ground/walls/trees) and only treat
// points as moving if they move DIFFERENTLY from the background. Standing still, the
// background speed is ~0, so this behaves exactly like the stationary workbench setup.
// Threat decisions still use each point's RELATIVE velocity (what the radar measures), so a
// chaser only counts if they are closing in on the radar, not just running too.
// [TUNE] MOVING_VEL_MS:   points within this of the background's speed are static and ignored.
// [TUNE] MIN_BG_POINTS:   fewer usable points than this -> assume the radar is standing still.
// [TUNE] LINK_M:          moving points within this of each other (side to side and front to back)
//                         are grouped into one cluster (one person).
// [TUNE] CLUSTER_GATE_M:  a cluster within this distance of where a track should be now continues it.
// [TUNE] APPROACH_FRAMES: frames the target must be tracked before alerting (2 = 0.2 s after
//                         it is first seen; the first frame counts as 1).
// [TUNE] MIN_APPROACH_HITS: of those frames, how many must have the cluster moving toward the radar.
// [TUNE] MIN_CLOSED_M:    smoothed distance must have dropped at least this much since tracking began.
// [TUNE] MIN_AVG_SPEED_MS: average closing speed over the track.
// [TUNE] AWAY_VEL_MS:     cluster average velocity above this = moving away; AWAY_FRAMES of those resets.
// [TUNE] MAX_BACKOFF_M:   if the target gets this much farther than its closest point, the track resets.
// [TUNE] GAP_FRAMES:      frames with no moving target tolerated mid-track (before it confirms).
// [TUNE] CLEAR_FRAMES:    once confirmed, a track with no points at all for this many frames is
//                         dropped. Until then the alert stays up with the last distance, so keep
//                         it short: a held distance goes stale while the person keeps walking.
// [TUNE] SMOOTH_ALPHA:    EMA weight for new distance / speed samples (lower = smoother, laggier).
// [TUNE] PRESENCE_GATE_M: someone who slows down or stops stops showing up as MOVING points, but
//                         still reflects. When a confirmed track has no moving cluster, any point
//                         (moving or not) within this of its last distance keeps it updated, so the
//                         distance stays live instead of freezing at the last moving reading.
// [TUNE] NEAR_HOLD_M:     a confirmed threat that stops within this distance stays a threat while
//                         it's still there (see PRESENCE_GATE_M), for at most NEAR_HOLD_MAX_FRAMES
//                         (10 s), so a table or wall where someone stopped can't keep it on forever.
// [TUNE] STALL_FRAMES:    beyond NEAR_HOLD_M, a confirmed threat that hasn't been approaching for
//                         this many frames in a row is cleared (someone who stops, or just sways,
//                         2 m away is no longer a threat).
// [TUNE] SWITCH_MARGIN_MS: the HUD only switches to another confirmed target if it is closing at
//                         least this much faster than the one shown (stops it flipping between two).
#define MOVING_VEL_MS     0.3f
#define MIN_BG_POINTS     5
#define LINK_M            0.5f
#define CLUSTER_GATE_M    0.8f
#define APPROACH_FRAMES   2      // was 3: confirm sooner
#define MIN_APPROACH_HITS 2      // was 3
#define MIN_CLOSED_M      0.25f  // was 0.5: this was the real wait (smoothing lags, so a walker
                                 // needed ~0.8 s to "close" 0.5 m)
#define MIN_AVG_SPEED_MS  0.2f   // was 0.3: lets very slow walkers (~0.4 m/s) confirm ~0.4 s sooner
#define AWAY_VEL_MS       0.1f
#define AWAY_FRAMES       2
#define MAX_BACKOFF_M     0.5f   // was 0.3: up close a body spans more distance and jitters more
#define GAP_FRAMES        3
#define CLEAR_FRAMES      3      // was 5 (1 s of a frozen distance): now 0.4 s, see PRESENCE_GATE_M
#define SMOOTH_ALPHA      0.6f   // was 0.5 with no speed correction: the distance lagged ~1 frame
#define FRAME_PERIOD_S    0.2f   // must match the frame period in frameCfg above
#define PRESENCE_GATE_M   0.5f
#define NEAR_HOLD_M       0.5f   // only hold the alert for someone within 0.5 m (was 1.5, then 1.0)
#define NEAR_HOLD_MAX_FRAMES 50   // 10 s at 5 Hz
#define STALL_FRAMES      3      // 0.6 s at 5 Hz
#define SWITCH_MARGIN_MS  0.3f
#define MAX_TRACKS        4
#define MAX_CLUSTERS      16
#define MAX_POINTS        256

static const uint8_t MAGIC_WORD[8] = {0x02, 0x01, 0x04, 0x03, 0x06, 0x05, 0x08, 0x07};

struct __attribute__((packed)) MMWaveFrameHeader {
    uint8_t magicWord[8];
    uint32_t version;
    uint32_t totalPacketLen;
    uint32_t platform;
    uint32_t frameNumber;
    uint32_t timeCpuCycles;
    uint32_t numDetectedObj;
    uint32_t numTLVs;
    uint32_t subFrameNumber;
};

struct __attribute__((packed)) TLVHeader {
    uint32_t type;
    uint32_t length;
};

struct __attribute__((packed)) DetectedObject {
    float x;
    float y;
    float z;
    float velocity;
};

static uint8_t packetBuffer[MAX_PACKET_SIZE];
static size_t packetLength = 0;
static size_t expectedPacketLength = 0;
static uint8_t syncBuffer[8] = {0};
static bool collectingPacket = false;

// One frame's cluster: a group of moving points close together (one person).
struct Cluster {
    float dist;      // median distance of the cluster's points (m)
    float vel;       // average radial velocity (m/s, negative = toward the radar)
    float angleDeg;  // angle of the cluster's average position
};

// One tracked target (persists between frames). Up to MAX_TRACKS at once.
struct Track {
    bool     active;
    bool     confirmed;     // passed the approach filter: a threat
    uint16_t frames;        // frames since the track started (incl. gaps)
    uint16_t approachHits;  // frames on this track where the cluster was approaching
    uint16_t holdFrames;    // frames held stopped within NEAR_HOLD_M
    uint8_t  miss;          // consecutive frames with no points for it
    uint8_t  away;          // consecutive frames moving away
    uint8_t  stall;         // consecutive frames NOT approaching
    float    smoothDist;    // EMA of the distance
    float    startDist;     // smoothed distance when the track started
    float    minDist;       // closest smoothed distance seen on this track
    float    lastDist;      // raw distance on the last frame it was seen
    float    lastVel;       // raw velocity on the last frame it was seen
    float    closing;       // EMA of the closing speed (m/s, positive = toward the radar)
    float    angleDeg;
};

static Track tracks[MAX_TRACKS];
static int shownTrack = -1;   // the track currently sent to the HUD (-1 = none)

static void resetTracks() {
    for (int i = 0; i < MAX_TRACKS; i++) tracks[i].active = false;
    shownTrack = -1;
}

// Where the track should be this frame: last seen distance moved by its velocity over the
// frames since then. A runner at 5 m/s covers 1 m per frame, more than CLUSTER_GATE_M, so
// clusters are matched against the prediction, not the lagging smoothed distance.
static float predictedDist(const Track& t) {
    float p = t.lastDist + t.lastVel * FRAME_PERIOD_S * (t.miss + 1);
    return (p > 0.0f) ? p : 0.0f;
}

static void startTrack(Track& t, const Cluster& c) {
    t = Track{};
    t.active = true;
    t.frames = 1;
    t.approachHits = (c.vel < MIN_APPROACH_VEL_MS) ? 1 : 0;
    t.smoothDist = t.startDist = t.minDist = t.lastDist = c.dist;
    t.lastVel = c.vel;
    t.closing = (c.vel < 0.0f) ? -c.vel : 0.0f;
    t.angleDeg = c.angleDeg;
}

// A cluster continues this track: update it and run the approach filter.
static void updateTrack(Track& t, const Cluster& c) {
    // Move the smoothed distance by the measured speed first, then blend in the new reading:
    // a plain average trails a runner by ~0.3 m, this doesn't lag at a steady speed.
    float prior = t.smoothDist + c.vel * FRAME_PERIOD_S * (t.miss + 1);
    t.smoothDist = prior + SMOOTH_ALPHA * (c.dist - prior);
    t.miss = 0;
    t.frames++;
    t.lastDist = c.dist;
    t.lastVel = c.vel;
    t.angleDeg = c.angleDeg;
    t.closing += SMOOTH_ALPHA * (-c.vel - t.closing);
    if (t.smoothDist < t.minDist) t.minDist = t.smoothDist;
    bool approaching = c.vel < MIN_APPROACH_VEL_MS;
    if (approaching) t.approachHits++;
    t.away = (c.vel > AWAY_VEL_MS) ? t.away + 1 : 0;
    t.stall = approaching ? 0 : t.stall + 1;

    // walking away (by velocity or by distance) -> not an approach: drop it. If they turn
    // around and come back, their approaching cluster starts a new track.
    if (t.away >= AWAY_FRAMES || t.smoothDist > t.minDist + MAX_BACKOFF_M) {
        t.active = false;
        return;
    }

    float closed = t.startDist - t.smoothDist;
    float avgSpeed = closed / (t.frames * FRAME_PERIOD_S);
    if (!t.confirmed && t.frames >= APPROACH_FRAMES && t.approachHits >= MIN_APPROACH_HITS &&
        closed >= MIN_CLOSED_M && avgSpeed >= MIN_AVG_SPEED_MS) {
        t.confirmed = true;
    }

    // stopped (or just swaying): beyond NEAR_HOLD_M no longer a threat; within it, held for
    // at most NEAR_HOLD_MAX_FRAMES
    if (!t.confirmed || t.stall < STALL_FRAMES) {
        t.holdFrames = 0;
    } else if (t.smoothDist > NEAR_HOLD_M || ++t.holdFrames >= NEAR_HOLD_MAX_FRAMES) {
        t.active = false;
    }
}

// No moving cluster continued this track. presenceDist: distance of any points (moving or not)
// still where a confirmed track was, or < 0 if none.
static void missTrack(Track& t, float presenceDist) {
    if (t.confirmed && presenceDist >= 0.0f) {
        // slowed down or stopped: still there, keep the distance live (speed 0 = not approaching)
        Cluster c = {presenceDist, 0.0f, t.angleDeg};
        updateTrack(t, c);
        return;
    }
    t.miss++;
    t.frames++;
    if (t.confirmed ? (t.miss >= CLEAR_FRAMES) : (t.miss > GAP_FRAMES)) t.active = false;
}

// ---------------------------------------------------------
// CONFIGURATION SENDER
// ---------------------------------------------------------
void sendRadarConfiguration() {
#ifdef USE_BRIDGE
    // Uses the Python script to bounce commands to the radar
    BRIDGE.println("ESP32_READY");
    for (size_t i = 0; i < NUM_CONFIG_COMMANDS; i++) {
        BRIDGE.println(RADAR_CONFIG_COMMANDS[i]);
        delay(200);
    }
    BRIDGE.println("CONFIG_SENT");
#else
    // Sends commands directly to the physical radar via hardware TX/RX pins
    Serial.println("[RADAR] Sending config to physical CLI port...");
    for (size_t i = 0; i < NUM_CONFIG_COMMANDS; i++) {
        Serial1.println(RADAR_CONFIG_COMMANDS[i]);
        delay(200);
    }
    Serial.println("[RADAR] Config sent.");
#endif
}

// Stop the radar's chirping and processing (the board stays powered but idles much cooler).
// sendRadarConfiguration() starts it again: its command list ends with sensorStart.
void sendRadarStop() {
#ifdef USE_BRIDGE
    BRIDGE.println("ESP32_READY");   // tells bridge.py the ESP answered, so it stops asking for config
    BRIDGE.println("sensorStop");
#else
    Serial1.println("sensorStop");
#endif
    Serial.println("[RADAR] sensorStop sent (HUD not connected).");
}

#ifdef USE_BRIDGE
// ---------------------------------------------------------
// CONFIG REQUEST FROM BRIDGE
// bridge.py sends this token when it starts, so the ESP re-sends the radar
// config without a manual reset. The token's first char ('S') appears nowhere
// else in it, so the simple matcher below never misses a match.
// ---------------------------------------------------------
static const char CFG_REQUEST_TOKEN[] = "SEND_RADAR_CFG";
static const size_t CFG_REQUEST_LEN = sizeof(CFG_REQUEST_TOKEN) - 1;
static size_t cfgRequestMatch = 0;

static bool isConfigRequest(uint8_t b) {
    if (b == (uint8_t)CFG_REQUEST_TOKEN[cfgRequestMatch]) {
        if (++cfgRequestMatch == CFG_REQUEST_LEN) {
            cfgRequestMatch = 0;
            return true;
        }
    } else {
        cfgRequestMatch = (b == (uint8_t)CFG_REQUEST_TOKEN[0]) ? 1 : 0;
    }
    return false;
}

// Drop whatever arrived while we were busy sending config (e.g. a duplicate
// request from the bridge), so it doesn't trigger a second config send.
static void drainSerialInput() {
    while (BRIDGE.available() > 0) BRIDGE.read();
    cfgRequestMatch = 0;
}
#endif

// ---------------------------------------------------------
// HARDWARE INITIALIZATION
// ---------------------------------------------------------
void setupRadarHardware() {
    pinMode(LED_PIN, OUTPUT);
    digitalWrite(LED_PIN, LOW);

#ifdef USE_BRIDGE
#ifdef BRIDGE_OVER_PI_UART
    // UART link to the Pi Zero W. setRxBufferSize() must come before begin().
    BRIDGE.setRxBufferSize(16384);
    BRIDGE.begin(BRIDGE_BAUD, SERIAL_8N1, PI_UART_RX, PI_UART_TX);
#else
    // USB serial to the laptop: opened at 921600 with a 16 KB RX buffer in esp_main.c
#endif
    delay(3000);
#else
    // Initialize the two physical UART ports for the PCB
    Serial1.begin(115200, SERIAL_8N1, RADAR_CLI_RX, RADAR_CLI_TX);
    Serial2.setRxBufferSize(16384);
    Serial2.begin(921600, SERIAL_8N1, RADAR_DATA_RX, RADAR_DATA_TX);
    delay(3000);
#endif

    // Radar stays off until the HUD connects over BLE (see updateRadarPower below).
    sendRadarStop();

#ifdef USE_BRIDGE
    drainSerialInput();
#endif
}

// ---------------------------------------------------------
// PACKET PARSING (Identical for both modes)
// ---------------------------------------------------------
void processRadarPacket(const uint8_t* data, size_t length) {
    if (length < HEADER_SIZE) return;

    MMWaveFrameHeader header;
    memcpy(&header, data, sizeof(header));

    if (header.totalPacketLen != length || header.numTLVs > 64) return;

    size_t offset = HEADER_SIZE;
    // Collect every point in the detection zone (static ones too: they tell us how fast
    // the radar itself is moving, and they show where someone who stopped still is).
    static float px[MAX_POINTS], py[MAX_POINTS], pd[MAX_POINTS], pv[MAX_POINTS];
    static float bgRatio[MAX_POINTS];
    uint32_t n = 0;

    for (uint32_t t = 0; t < header.numTLVs; t++) {
        if (offset + TLV_HEADER_SIZE > length) return;

        TLVHeader tlv;
        memcpy(&tlv, data + offset, sizeof(tlv));
        offset += TLV_HEADER_SIZE;

        if (tlv.length > length - offset) return;

        if (tlv.type == TLV_TYPE_POINT_CLOUD) {
            uint32_t objectCount = tlv.length / sizeof(DetectedObject);

            for (uint32_t i = 0; i < objectCount; i++) {
                DetectedObject obj;
                memcpy(&obj, data + offset + i * sizeof(DetectedObject), sizeof(DetectedObject));

                float d = sqrtf(obj.x * obj.x + obj.y * obj.y);
                if (d >= MIN_DIST_M && d <= MAX_DIST_M && n < MAX_POINTS) {
                    px[n] = RADAR_X_SIGN * obj.x;   // left/right swap, see RADAR_X_SIGN
                    py[n] = obj.y;
                    pd[n] = d;
                    pv[n] = obj.velocity;
                    n++;
                }
            }
        }
        offset += tlv.length;
    }

    // Background speed: a static point at angle theta reads v = vBg * cos(theta), so the median
    // of v / cos(theta) over the points is the radar's own speed away from the scene.
    // Clamped to >= 0: the radar faces backwards, so the scene can only recede; this also
    // stops a big approaching target from being mistaken for the background.
    uint32_t nb = 0;
    for (uint32_t k = 0; k < n; k++) {
        float cosT = (pd[k] > 0.01f) ? py[k] / pd[k] : 0.0f;
        if (cosT >= 0.5f) bgRatio[nb++] = pv[k] / cosT;   // within +-60 deg of straight back
    }
    float vBg = 0.0f;
    if (nb >= MIN_BG_POINTS) {
        std::nth_element(bgRatio, bgRatio + nb / 2, bgRatio + nb);
        vBg = std::max(0.0f, bgRatio[nb / 2]);
    }

    // Moving points: those that move differently from the background.
    static bool mv[MAX_POINTS];
    for (uint32_t k = 0; k < n; k++) {
        float cosT = (pd[k] > 0.01f) ? py[k] / pd[k] : 0.0f;
        mv[k] = fabsf(pv[k] - vBg * cosT) >= MOVING_VEL_MS;
    }

    // Group the moving points into clusters: points within LINK_M of each other (chained)
    // are one person. Distance = median of the cluster (body parts spread out and the closest
    // point hops between them), velocity = average.
    static int8_t label[MAX_POINTS];
    static uint16_t stack[MAX_POINTS];
    static float tmp[MAX_POINTS];
    Cluster cl[MAX_CLUSTERS];
    int nc = 0;
    for (uint32_t k = 0; k < n; k++) label[k] = -1;
    for (uint32_t k = 0; k < n && nc < MAX_CLUSTERS; k++) {
        if (!mv[k] || label[k] >= 0) continue;
        uint32_t top = 0;
        stack[top++] = k;
        label[k] = nc;
        uint32_t m = 0;
        float sv = 0.0f, sx = 0.0f, sy = 0.0f;
        while (top > 0) {
            uint16_t i = stack[--top];
            tmp[m++] = pd[i];
            sv += pv[i]; sx += px[i]; sy += py[i];
            for (uint32_t j = 0; j < n; j++) {
                if (!mv[j] || label[j] >= 0) continue;
                float dx = px[j] - px[i], dy = py[j] - py[i];
                if (dx * dx + dy * dy <= LINK_M * LINK_M) {
                    label[j] = nc;
                    stack[top++] = j;
                }
            }
        }
        std::nth_element(tmp, tmp + m / 2, tmp + m);
        cl[nc].dist = tmp[m / 2];
        cl[nc].vel = sv / m;
        cl[nc].angleDeg = atan2f(sx / m, sy / m) * (180.0f / M_PI);
        nc++;
    }

    // Match clusters to tracks: repeatedly take the closest (track, cluster) pair, measured
    // from where the track should be now, until nothing is left within the gate.
    bool clUsed[MAX_CLUSTERS] = {false};
    bool trSeen[MAX_TRACKS] = {false};
    for (;;) {
        int bt = -1, bc = -1;
        float best = 1e9f;
        for (int i = 0; i < MAX_TRACKS; i++) {
            if (!tracks[i].active || trSeen[i]) continue;
            float pred = predictedDist(tracks[i]);
            float gate = CLUSTER_GATE_M * (tracks[i].miss + 1);
            for (int j = 0; j < nc; j++) {
                if (clUsed[j]) continue;
                float e = fabsf(cl[j].dist - pred);
                if (e <= gate && e < best) { best = e; bt = i; bc = j; }
            }
        }
        if (bt < 0) break;
        trSeen[bt] = clUsed[bc] = true;
        updateTrack(tracks[bt], cl[bc]);
    }

    // Tracks with no moving cluster this frame: is anything (moving or not) still where a
    // confirmed one was? (Someone who slowed down or stopped; see PRESENCE_GATE_M.)
    for (int i = 0; i < MAX_TRACKS; i++) {
        Track& t = tracks[i];
        if (!t.active || trSeen[i]) continue;
        float presence = -1.0f;
        if (t.confirmed) {
            uint32_t m = 0;
            for (uint32_t k = 0; k < n; k++) {
                if (fabsf(pd[k] - t.lastDist) <= PRESENCE_GATE_M) tmp[m++] = pd[k];
            }
            if (m > 0) {
                std::nth_element(tmp, tmp + m / 2, tmp + m);
                presence = tmp[m / 2];
            }
        }
        missTrack(t, presence);
    }

    // Approaching clusters no track claimed start new tracks: in a free slot, or else in place
    // of the unconfirmed track that has gone longest without points.
    for (int j = 0; j < nc; j++) {
        if (clUsed[j] || cl[j].vel >= MIN_APPROACH_VEL_MS) continue;
        int slot = -1;
        for (int i = 0; i < MAX_TRACKS && slot < 0; i++) {
            if (!tracks[i].active) slot = i;
        }
        for (int i = 0; i < MAX_TRACKS && slot < 0; i++) {
            if (!tracks[i].confirmed && tracks[i].miss > 0) slot = i;
        }
        if (slot < 0) continue;   // all slots busy with live targets
        if (slot == shownTrack) shownTrack = -1;
        startTrack(tracks[slot], cl[j]);
    }

    // Report the confirmed track closing in fastest. Stick with the one already shown unless
    // another is closing at least SWITCH_MARGIN_MS faster.
    int pick = -1;
    for (int i = 0; i < MAX_TRACKS; i++) {
        if (tracks[i].active && tracks[i].confirmed &&
            (pick < 0 || tracks[i].closing > tracks[pick].closing)) pick = i;
    }
    if (shownTrack >= 0 && shownTrack != pick && tracks[shownTrack].active &&
        tracks[shownTrack].confirmed &&
        tracks[pick].closing < tracks[shownTrack].closing + SWITCH_MARGIN_MS) {
        pick = shownTrack;
    }
    shownTrack = pick;

    VehicleThreat primaryThreat = {999.0f, 0.0f, 0.0f, false};
    if (pick >= 0) {
        const Track& t = tracks[pick];
        primaryThreat.distance_m = t.smoothDist;
        primaryThreat.approach_angle_deg = t.angleDeg;
        primaryThreat.closing_speed_mps = (t.closing > 0.0f) ? t.closing : 0.0f;
        primaryThreat.isValid = true;
    }

    // FIX: Restructured this entire block so xQueueSend happens unconditionally
    if (primaryThreat.isValid) {
        digitalWrite(LED_PIN, HIGH);
        
#ifdef USE_BRIDGE
        BRIDGE.print("THREAT_DETECTED Dist: ");
        BRIDGE.println(primaryThreat.distance_m);
#else
        // Only print debug info if we aren't using the USB bridge 
        // (printing this mid-stream can confuse the Python script)
        Serial.printf("TARGET_ALERT | Dist: %5.2fm | Speed: %5.1fm/s\n",
                      primaryThreat.distance_m,
                      primaryThreat.closing_speed_mps);
#endif
    } else {
        digitalWrite(LED_PIN, LOW);
#ifdef USE_BRIDGE
        BRIDGE.println("CLEAR");
#endif
    }

    // --- ALWAYS send to Bluetooth, even if empty ---
    if (radarQueue != NULL) {
        xQueueSend(radarQueue, &primaryThreat, (TickType_t)0);
    }
}

void resetPacketParser() {
    packetLength = 0;
    expectedPacketLength = 0;
    collectingPacket = false;
}

void receiveRadarByte(uint8_t value) {
    if (!collectingPacket) {
        memmove(syncBuffer, syncBuffer + 1, 7);
        syncBuffer[7] = value;

        if (memcmp(syncBuffer, MAGIC_WORD, 8) == 0) {
            memcpy(packetBuffer, MAGIC_WORD, 8);
            packetLength = 8;
            expectedPacketLength = 0;
            collectingPacket = true;
        }
        return;
    }

    if (packetLength >= MAX_PACKET_SIZE) {
        resetPacketParser();
        return;
    }

    packetBuffer[packetLength++] = value;

    if (packetLength == HEADER_SIZE) {
        uint32_t totalLength;
        memcpy(&totalLength, packetBuffer + 12, sizeof(totalLength));

        if (totalLength < HEADER_SIZE || totalLength > MAX_PACKET_SIZE) {
            resetPacketParser();
            return;
        }
        expectedPacketLength = totalLength;
    }

    if (expectedPacketLength > 0 && packetLength == expectedPacketLength) {
        processRadarPacket(packetBuffer, packetLength);
        resetPacketParser();
    }
}

// ---------------------------------------------------------
// RADAR ON/OFF WITH THE HUD
// The radar only runs while the HUD Pi is connected over BLE, so it doesn't heat up while
// the HUD is off. The HUD connects when ./run_hud.sh starts and the link drops when the HUD
// quits (hud_launcher.py also disconnects it explicitly), crashes or loses power.
// RADAR_OFF_DELAY_MS rides through the HUD's normal BLE reconnects without restarting the radar.
// ---------------------------------------------------------
#define RADAR_OFF_DELAY_MS 15000

// RADAR_ALWAYS_ON: for testing without the HUD. The radar starts right after the ESP boots and
// never stops, whether or not the HUD is connected. Comment it out to go back to radar-follows-HUD.
// #define RADAR_ALWAYS_ON

static bool radarRunning = false;
static bool hudSeen = false;        // HUD connected at least once since the last stop
static uint32_t lastHudMs = 0;      // millis() when the HUD was last seen connected

static void updateRadarPower() {
    uint32_t now = millis();
    if (bleHudConnected()) {
        hudSeen = true;
        lastHudMs = now;
    }
#ifdef RADAR_ALWAYS_ON
    bool wanted = true;
#else
    bool wanted = hudSeen && (now - lastHudMs < RADAR_OFF_DELAY_MS);
#endif

    if (wanted && !radarRunning) {
        Serial.println("[RADAR] HUD connected: starting radar");
        resetPacketParser();
        resetTracks();
        sendRadarConfiguration();   // ~6 s: full config, ends with sensorStart
#ifdef USE_BRIDGE
        drainSerialInput();
#endif
        radarRunning = true;
    } else if (!wanted && radarRunning) {
        Serial.println("[RADAR] HUD gone: stopping radar");
        sendRadarStop();
        resetPacketParser();
        resetTracks();
        digitalWrite(LED_PIN, LOW);
        radarRunning = false;
        hudSeen = false;
    }
}

// ---------------------------------------------------------
// THE RTOS SENSOR TASK
// ---------------------------------------------------------
void readRadarTask(void *pvParameters) {
    for (;;) {
        updateRadarPower();
#ifdef USE_BRIDGE
        // Read binary data funneled down the laptop USB cable
        while (BRIDGE.available() > 0) {
            uint8_t value = (uint8_t)BRIDGE.read();
            if (isConfigRequest(value)) {
                // bridge.py (re)started: restore the radar's state (running or stopped)
                resetPacketParser();
                if (radarRunning) sendRadarConfiguration();
                else sendRadarStop();
                drainSerialInput();
                break;
            }
            receiveRadarByte(value);
        }
#else
        // Read binary data directly from the physical radar pin
        while (Serial2.available() > 0) {
            uint8_t value = (uint8_t)Serial2.read();
            receiveRadarByte(value);
        }
#endif
        // Yield to the RTOS scheduler
        vTaskDelay(pdMS_TO_TICKS(5));
    }
}