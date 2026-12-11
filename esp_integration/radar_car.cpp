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

// RADAR_DEBUG_LOG: print one "DBG,..." line per radar frame (what was seen + tracker state).
//   bridge.py saves these to a CSV in ~/radar_logs/ and prints when a car is first seen, when
//   tracks start / restart (and why) and when a threat is confirmed. Comment out to turn off.
// #define RADAR_DEBUG_LOG

#define BRIDGE_BAUD   921600   // must match ESP_BAUD in bridge.py
#define PI_UART_RX    26       // J2 pin 8, from Pi GPIO14 (TX)
#define PI_UART_TX    25       // J2 pin 7, to Pi GPIO15 (RX)

#ifdef BRIDGE_OVER_PI_UART
#define BRIDGE Serial2         // hardware UART2 on IO26/IO25; USB Serial stays free for debug logs
#else
#define BRIDGE Serial          // USB serial to the laptop
#endif

#ifdef USE_BRIDGE
#define DBG_OUT BRIDGE         // debug lines go to bridge.py, which logs them
#else
#define DBG_OUT Serial
#endif

// --- ESP32 Hardware Pins (Used only when PCB arrives) ---
#define RADAR_CLI_RX  16  
#define RADAR_CLI_TX  17  
#define RADAR_DATA_RX 19  
#define RADAR_DATA_TX 18  
#define LED_PIN       2

// CAR config: long range (~70 m), 10 Hz frames (frameCfg ... 100 ms), static clutter removal on,
// CFAR range FOV 0-72 m, Doppler FOV +-10 m/s.
//   range:  max range = ADC rate * c / (2 * slope): 10 Msps, slope 19 MHz/us -> ~79 m of range
//           bins, ~71 m usable, 0.31 m resolution. (Was slope 38 -> ~36 m, 0.15 m.)
//   speed:  3 TX x (10 + 36 us) per chirp -> max closing speed ~9 m/s (20 mph), unchanged.
//   loops:  32 per frame (was 16): +3 dB of signal for far cars, speed steps 0.56 m/s (was 1.1).
//           Transmit time ~35 ms per second (was ~17), so the board runs somewhat warmer.
//           Radar cube 256 x 32 x 12 antennas = 384 KB; 64 loops would not fit in its memory.
//   A car's echo at 70 m is ~15 dB weaker than at 30 m, so detection out there is the limit:
//   expect it to depend on the mounting/enclosure. Next steps if it's short: CFAR threshold 9 -> 8.
static const char* RADAR_CONFIG_COMMANDS[] = {
    "sensorStop", "flushCfg", "dfeDataOutputMode 1", "channelCfg 15 7 0",
    "adcCfg 2 1", "adcbufCfg -1 0 1 1 1",
    "profileCfg 0 60 10 6 36 0 0 19 1 256 10000 0 0 158",
    "chirpCfg 0 0 0 0 0 0 0 1", "chirpCfg 1 1 0 0 0 0 0 2", "chirpCfg 2 2 0 0 0 0 0 4",
    "frameCfg 0 2 32 0 100 1 0", "lowPower 0 0", "guiMonitor -1 1 1 0 0 0 1",
    "cfarCfg -1 0 2 8 4 3 0 9 1", "cfarCfg -1 1 0 4 2 3 1 9 1",
    "multiObjBeamForming -1 1 0.5", "clutterRemoval -1 1",
    "calibDcRangeSig -1 0 -5 8 256", "extendedMaxVelocity -1 0",
    "lvdsStreamCfg -1 0 0 0",
    "compRangeBiasAndRxChanPhase 0.0 1 0 -1 0 1 0 -1 0 1 0 -1 0 1 0 -1 0 1 0 -1 0 1 0 -1 0",
    "measureRangeBiasAndRxChanPhase 0 1.5 0.2",
    "CQRxSatMonitor 0 3 5 121 0", "CQSigImgMonitor 0 127 4",
    "analogMonitor 0 0", "aoaFovCfg -1 -90 90 -90 90",
    "cfarFovCfg -1 0 0 72.0", "cfarFovCfg -1 1 -10.0 10.0",
    "calibData 0 0 0", "sensorStart"
};

static const size_t NUM_CONFIG_COMMANDS = sizeof(RADAR_CONFIG_COMMANDS) / sizeof(RADAR_CONFIG_COMMANDS[0]);

#define HEADER_SIZE 40
#define TLV_HEADER_SIZE 8
#define MAX_PACKET_SIZE 8192
#define TLV_TYPE_POINT_CLOUD 1

// --- detection parameters (CAR: a vehicle closing in on the bike from up to 30 m back) ---
#define MIN_REAR_DIST_M    0.00f
#define MAX_REAR_DIST_M    70.0f   // was 30
#define MAX_LANE_OFFSET_M  3.0f   // was 6.0: your lane + the next one; skips sidewalks/parked cars
// Left/right as mounted: -1 swaps the radar's left and right (it's mounted so a car on the left
// read as right), so the angle sent to the HUD matches the rider's left/right. 1 = as the radar reports.
#define RADAR_X_SIGN       -1.0f
// Approaching = closing faster than 0.8 m/s (1.8 mph). The radar measures speed in steps (~0.56 m/s
// with 32 loops), so a single step (fidgeting, a flag, a bush) still doesn't count, but two steps
// (1.1 m/s, a car creeping up at 2.5 mph) do. SENSITIVITY OVER FALSE ALARMS: a car right behind
// the bike must not be missed, so this was lowered from -1.5 (3 steps, 3.8 mph), which let slow
// cars through. (Before that it was -0.45, which locked onto anything moving near the radar.)
#define MIN_APPROACH_VEL_MS -0.8f   // was -1.5
// Points closer than this are never picked as a new target (the bike's own wheel / rack). A
// tracked car still counts once it gets this close.
#define NEAR_IGNORE_M      0.8f     // was 1.5: a car right behind the bike couldn't start a track

// --- proximity alert: anything moving right behind the bike is a threat, closing or not ---
// The approach filter below only fires for something CLOSING in. A car following at the bike's
// speed, or creeping too slowly to read as approaching, never would. So separately: any moving
// point (moving relative to the background, see MOVING_VEL_MS) in the lane within PROXIMITY_M
// that isn't moving away, seen PROX_FRAMES frames in a row (one missed frame tolerated), is
// reported as a threat. Expect false alarms from cyclists / people moving right behind the bike.
// [TUNE] PROXIMITY_M: how close counts as "right behind" (0 = proximity alert off).
#define PROXIMITY_M        6.0f
#define PROX_FRAMES        3        // 0.3 s at 10 Hz
#define PROX_GROUP_M       1.0f     // points within this of the nearest one are averaged with it

// --- approach filter: only alert on a vehicle that keeps closing in ---
// The radar runs at 10 Hz (frameCfg ... 100 ms), so 1 frame = 100 ms.
// A single radar point is unreliable: a car returns many points (bumper, grille, wheels,
// mirrors) and the closest one hops between them frame to frame. So each frame we group all
// the moving points around the target into one cluster and use the cluster's AVERAGE
// distance and AVERAGE velocity instead.
// Cars move far per frame (15 m/s closing = 1.5 m per frame), so the next frame's cluster is
// searched around a PREDICTED distance (last distance + velocity * elapsed time) rather than
// around the lagging smoothed distance.
// Radar on the move (carried by a runner / on the bike): everything static now shows a Doppler
// velocity too, because the radar itself is moving away from it. Each frame we estimate that
// "background" speed from the point cloud (most points are ground/walls/trees) and only treat
// points as moving if they move DIFFERENTLY from the background. Standing still, the
// background speed is ~0, so this behaves exactly like the stationary workbench setup.
// Threat decisions still use each point's RELATIVE velocity (what the radar measures), so a
// chaser only counts if they are closing in on the radar, not just running too.
// [TUNE] MOVING_VEL_MS:   points within this of the background's speed are static and ignored.
// [TUNE] MIN_BG_POINTS:   fewer usable points than this -> assume the radar is standing still.
// [TUNE] CLUSTER_GATE_M:  moving points within this distance of the target belong to it (one car).
// [TUNE] APPROACH_FRAMES: frames the target must be tracked before alerting (3 = 0.3 s).
// [TUNE] MIN_APPROACH_HITS: of those frames, how many must have the cluster moving toward the radar.
// [TUNE] MIN_CLOSED_M:    smoothed distance must have dropped at least this much since tracking began.
// [TUNE] MIN_AVG_SPEED_MS: average closing speed over the track.
// [TUNE] AWAY_VEL_MS:     cluster average velocity above this = moving away; AWAY_FRAMES of those resets.
// [TUNE] MAX_BACKOFF_M:   if the target gets this much farther than its closest point, the track resets.
// [TUNE] GAP_FRAMES:      frames with no moving target tolerated mid-track.
// [TUNE] CLEAR_FRAMES:    once alerting, keep the alert through this many missing frames.
// [TUNE] SMOOTH_ALPHA:    EMA weight for new distance samples (lower = smoother, laggier).
// [TUNE] STALL_FRAMES:    an unconfirmed track that isn't approaching for this many frames in a row
//                         is dropped, so the tracker looks for something else.
// [TUNE] MAX_UNCONFIRMED_FRAMES: an unconfirmed track older than this is dropped, so it can never
//                         get stuck on one thing (2.5 s: long enough for a slow car to confirm).
#define MOVING_VEL_MS     0.45f
#define MIN_BG_POINTS     5
#define CLUSTER_GATE_M    2.5f   // a car is ~4.5 m long; the radar mostly sees its front half
#define APPROACH_FRAMES   3       // was 5: confirm sooner
#define MIN_APPROACH_HITS 2       // was 4: 2 of the first 3 frames approaching is enough
#define MIN_CLOSED_M      0.4f    // was 1.0: a slow car needed over 1 s to close 1 m
#define MIN_AVG_SPEED_MS  0.5f    // was 1.0: the track must close at >= 0.5 m/s on average
#define AWAY_VEL_MS       0.2f
#define AWAY_FRAMES       3
#define MAX_BACKOFF_M     1.0f
#define GAP_FRAMES        5
#define CLEAR_FRAMES      5
#define SMOOTH_ALPHA      0.6f
#define FRAME_PERIOD_S    0.1f   // must match the frame period in frameCfg above
#define STALL_FRAMES      4       // was 3: a slow car's speed reading flickers below the bar
#define MAX_UNCONFIRMED_FRAMES 25   // 2.5 s at 10 Hz (was 1 s: slow cars timed out first)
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

// One frame's target: the cluster of moving points around the person.
struct Cluster {
    bool  found;
    float dist;      // average distance of the cluster's points (m)
    float vel;       // average radial velocity (m/s, negative = toward the radar)
    float angleDeg;  // angle of the cluster's average position
};

// approach tracker state (persists between frames)
static bool     tracking = false;     // following a target
static bool     confirmed = false;    // currently reporting a threat
static uint16_t trackFrames = 0;      // frames since the track started (incl. gaps)
static uint16_t approachHits = 0;     // frames on this track where the cluster was approaching
static uint8_t  missStreak = 0;       // consecutive frames with no target
static uint8_t  awayStreak = 0;       // consecutive frames with the cluster moving away
static uint8_t  stallStreak = 0;      // consecutive frames the cluster was NOT approaching
static float    smoothDist = 0.0f;    // EMA of the target's distance
static float    startDist = 0.0f;     // smoothed distance when the track started
static float    minDist = 0.0f;       // closest smoothed distance seen on this track
static float    lastDist = 0.0f;      // raw cluster distance on the last frame it was seen
static float    lastVel = 0.0f;       // raw cluster velocity on the last frame it was seen
static VehicleThreat lastGood = {999.0f, 0.0f, 0.0f, false};
// What the tracker did this frame, for the debug log ("" = nothing special):
//   start      new track                       new_target  cluster too far from the prediction
//   reset_away moving away for AWAY_FRAMES     reset_backoff  distance grew by MAX_BACKOFF_M
//   reset_gap  lost for more than GAP_FRAMES   alert_end   lost for CLEAR_FRAMES while alerting
//   stall      unconfirmed, not approaching    stuck       unconfirmed for MAX_UNCONFIRMED_FRAMES
//   confirmed  became a threat this frame      proximity   proximity alert started (no track)
static const char* trackEvent = "";

// proximity alert state (see PROXIMITY_M)
static uint8_t proxStreak = 0;   // frames in a row with something moving within PROXIMITY_M
static uint8_t proxMiss = 0;     // frames in a row without it
static bool    proxAlert = false;

// Where the tracked car should be this frame: last seen distance moved by its velocity
// over the frames since then (missStreak misses + this one).
static float predictedDist() {
    float p = lastDist + lastVel * FRAME_PERIOD_S * (missStreak + 1);
    return (p > 0.0f) ? p : 0.0f;
}

static void resetTrack() {
    tracking = false;
    confirmed = false;
    trackFrames = 0;
    approachHits = 0;
    missStreak = 0;
    awayStreak = 0;
    stallStreak = 0;
}

static void startTrack(const Cluster& c) {
    resetTrack();
    tracking = true;
    trackFrames = 1;
    approachHits = (c.vel < MIN_APPROACH_VEL_MS) ? 1 : 0;
    smoothDist = startDist = minDist = lastDist = c.dist;
    lastVel = c.vel;
}

// Takes this frame's target cluster, returns what should actually be reported.
static VehicleThreat confirmThreat(const Cluster& c) {
    VehicleThreat none = {999.0f, 0.0f, 0.0f, false};
    trackEvent = "";

    if (!c.found) {
        if (!tracking) return none;
        missStreak++;
        trackFrames++;
        if (confirmed) {
            if (missStreak < CLEAR_FRAMES) return lastGood;   // ride through short dropouts
            resetTrack();
            trackEvent = "alert_end";
            return none;
        }
        if (missStreak > GAP_FRAMES) {                         // stopped moving: forget it
            resetTrack();
            trackEvent = "reset_gap";
        }
        return none;
    }

    if (!tracking || fabsf(c.dist - predictedDist()) > CLUSTER_GATE_M * (missStreak + 1)) {
        // nothing tracked yet, or a different object: start over (drops any alert)
        trackEvent = tracking ? "new_target" : "start";
        startTrack(c);
        return none;
    }

    missStreak = 0;
    lastDist = c.dist;
    lastVel = c.vel;
    trackFrames++;
    smoothDist += SMOOTH_ALPHA * (c.dist - smoothDist);
    if (smoothDist < minDist) minDist = smoothDist;
    if (c.vel < MIN_APPROACH_VEL_MS) approachHits++;
    awayStreak = (c.vel > AWAY_VEL_MS) ? awayStreak + 1 : 0;
    stallStreak = (c.vel < MIN_APPROACH_VEL_MS) ? 0 : stallStreak + 1;

    // walking away (by velocity or by distance) -> not an approach: start over
    if (awayStreak >= AWAY_FRAMES || smoothDist > minDist + MAX_BACKOFF_M) {
        trackEvent = (awayStreak >= AWAY_FRAMES) ? "reset_away" : "reset_backoff";
        startTrack(c);
        return none;
    }

    float closed = startDist - smoothDist;
    float avgSpeed = closed / (trackFrames * FRAME_PERIOD_S);
    if (!confirmed && trackFrames >= APPROACH_FRAMES && approachHits >= MIN_APPROACH_HITS &&
        closed >= MIN_CLOSED_M && avgSpeed >= MIN_AVG_SPEED_MS) {
        confirmed = true;
        trackEvent = "confirmed";
    }
    if (!confirmed) {
        // not getting anywhere: let go, so the next frame can pick a different target
        if (stallStreak >= STALL_FRAMES || trackFrames >= MAX_UNCONFIRMED_FRAMES) {
            trackEvent = (stallStreak >= STALL_FRAMES) ? "stall" : "stuck";
            resetTrack();
        }
        return none;
    }

    lastGood.distance_m = smoothDist;
    lastGood.approach_angle_deg = c.angleDeg;
    lastGood.closing_speed_mps = (c.vel < 0.0f) ? -c.vel : 0.0f;
    lastGood.isValid = true;
    return lastGood;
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
    // the radar itself is moving).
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

                if (obj.y >= MIN_REAR_DIST_M && obj.y <= MAX_REAR_DIST_M &&
                    fabsf(obj.x) <= MAX_LANE_OFFSET_M && n < MAX_POINTS) {
                    px[n] = RADAR_X_SIGN * obj.x;   // left/right swap, see RADAR_X_SIGN
                    py[n] = obj.y;
                    pd[n] = sqrtf(obj.x * obj.x + obj.y * obj.y);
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
    uint32_t nAll = n;                       // debug log: points in the detection zone
    float farAll = -1.0f;
    for (uint32_t k = 0; k < n; k++) if (pd[k] > farAll) farAll = pd[k];

    float vBg = 0.0f;
    if (nb >= MIN_BG_POINTS) {
        std::nth_element(bgRatio, bgRatio + nb / 2, bgRatio + nb);
        vBg = std::max(0.0f, bgRatio[nb / 2]);
    }

    // Keep only points that move differently from the background (= actually moving).
    uint32_t moving = 0;
    for (uint32_t k = 0; k < n; k++) {
        float cosT = (pd[k] > 0.01f) ? py[k] / pd[k] : 0.0f;
        if (fabsf(pv[k] - vBg * cosT) >= MOVING_VEL_MS) {
            px[moving] = px[k]; py[moving] = py[k]; pd[moving] = pd[k]; pv[moving] = pv[k];
            moving++;
        }
    }
    n = moving;

    // debug log: nearest approaching moving point, farthest moving point
    float nearAppD = -1.0f, nearAppV = 0.0f, farMovD = -1.0f, farMovV = 0.0f;
    for (uint32_t k = 0; k < n; k++) {
        if (pv[k] < MIN_APPROACH_VEL_MS && (nearAppD < 0.0f || pd[k] < nearAppD)) {
            nearAppD = pd[k]; nearAppV = pv[k];
        }
        if (pd[k] > farMovD) { farMovD = pd[k]; farMovV = pv[k]; }
    }

    // Pick the cluster centre: where the tracked car should be now, or else the FASTEST
    // approaching point beyond NEAR_IGNORE_M (a car closing in beats anything small moving
    // near the radar; ties go to the closer point).
    Cluster c = {false, 0.0f, 0.0f, 0.0f};
    float seed = -1.0f;
    if (tracking) {
        seed = predictedDist();
    } else {
        float seedVel = 0.0f;
        for (uint32_t k = 0; k < n; k++) {
            if (pd[k] < NEAR_IGNORE_M || pv[k] >= MIN_APPROACH_VEL_MS) continue;
            if (seed < 0.0f || pv[k] < seedVel || (pv[k] == seedVel && pd[k] < seed)) {
                seed = pd[k];
                seedVel = pv[k];
            }
        }
    }
    if (seed >= 0.0f) {
        float gate = CLUSTER_GATE_M * (missStreak + 1);
        float sd = 0.0f, sv = 0.0f, sx = 0.0f, sy = 0.0f;
        uint32_t m = 0;
        for (uint32_t k = 0; k < n; k++) {
            if (fabsf(pd[k] - seed) <= gate) {
                sd += pd[k]; sv += pv[k]; sx += px[k]; sy += py[k];
                m++;
            }
        }
        if (m > 0) {
            c.found = true;
            c.dist = sd / m;
            c.vel = sv / m;
            c.angleDeg = atan2f(sx / m, sy / m) * (180.0f / M_PI);
        }
    }

    // only report a target that has been continuously approaching (see approach filter above)
    VehicleThreat primaryThreat = confirmThreat(c);

    // Proximity alert (see PROXIMITY_M): nearest moving, not-receding point right behind the bike.
    float proxD = -1.0f;
    uint32_t proxK = 0;
    for (uint32_t k = 0; k < n; k++) {
        if (pd[k] >= NEAR_IGNORE_M && pd[k] <= PROXIMITY_M && pv[k] <= AWAY_VEL_MS &&
            (proxD < 0.0f || pd[k] < proxD)) {
            proxD = pd[k];
            proxK = k;
        }
    }
    VehicleThreat proxThreat = {999.0f, 0.0f, 0.0f, false};
    if (proxD >= 0.0f) {
        float sd = 0.0f, sv = 0.0f, sx = 0.0f, sy = 0.0f;
        uint32_t m = 0;
        for (uint32_t k = 0; k < n; k++) {
            if (fabsf(pd[k] - pd[proxK]) <= PROX_GROUP_M) {
                sd += pd[k]; sv += pv[k]; sx += px[k]; sy += py[k];
                m++;
            }
        }
        proxThreat.distance_m = sd / m;
        proxThreat.approach_angle_deg = atan2f(sx / m, sy / m) * (180.0f / M_PI);
        proxThreat.closing_speed_mps = (sv < 0.0f) ? -sv / m : 0.0f;
        proxThreat.isValid = true;
        if (proxStreak < 255) proxStreak++;
        proxMiss = 0;
    } else if (++proxMiss >= 2) {
        proxStreak = 0;
    }
    bool proxNow = proxStreak >= PROX_FRAMES && proxThreat.isValid;
    if (proxNow && !proxAlert && trackEvent[0] == '\0') trackEvent = "proximity";
    proxAlert = proxStreak >= PROX_FRAMES;
    // A confirmed closing car wins; otherwise report what's right behind the bike.
    if (!primaryThreat.isValid && proxNow) primaryThreat = proxThreat;

#ifdef RADAR_DEBUG_LOG
    // One line per frame; bridge.py turns these into a CSV (column names are in bridge.py).
    DBG_OUT.printf("DBG,%lu,%lu,%lu,%.2f,%.2f,%.2f,%.2f,%.2f,%.2f,%d,%.2f,%.2f,%.1f,"
                   "%d,%u,%u,%u,%.2f,%.2f,%d,%.2f,%s\n",
                   (unsigned long)header.frameNumber, (unsigned long)nAll, (unsigned long)n,
                   farAll, vBg, nearAppD, nearAppV, farMovD, farMovV,
                   c.found ? 1 : 0, c.found ? c.dist : -1.0f, c.vel, c.angleDeg,
                   tracking ? 1 : 0, (unsigned)trackFrames, (unsigned)approachHits,
                   (unsigned)missStreak, tracking ? smoothDist : -1.0f,
                   tracking ? startDist - smoothDist : 0.0f, confirmed ? 1 : 0,
                   primaryThreat.isValid ? primaryThreat.distance_m : -1.0f, trackEvent);
#endif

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
        resetTrack();
        proxStreak = proxMiss = 0;
        proxAlert = false;
        sendRadarConfiguration();   // ~6 s: full config, ends with sensorStart
#ifdef USE_BRIDGE
        drainSerialInput();
#endif
        radarRunning = true;
    } else if (!wanted && radarRunning) {
        Serial.println("[RADAR] HUD gone: stopping radar");
        sendRadarStop();
        resetPacketParser();
        resetTrack();
        proxStreak = proxMiss = 0;
        proxAlert = false;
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