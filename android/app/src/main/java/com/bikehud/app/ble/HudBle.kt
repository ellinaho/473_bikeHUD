package com.bikehud.app.ble

import android.Manifest
import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothGatt
import android.bluetooth.BluetoothGattCallback
import android.bluetooth.BluetoothGattCharacteristic
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.bluetooth.BluetoothStatusCodes
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanFilter
import android.bluetooth.le.ScanResult
import android.bluetooth.le.ScanSettings
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.ParcelUuid
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow

/**
 * BLE link to the helmet Pi. Phone is the central, Pi is the peripheral
 * (pi_integration/phone_receiver.py, kept connectable by pi_integration/ble_watchdog.py).
 * - first connect scans for the nav service, then the Pi's address is saved and reused
 * - needs BLUETOOTH_SCAN + BLUETOOTH_CONNECT (or location on Android 10/11), state is NO_PERMISSION otherwise
 *
 * RECONNECT: after connect(), the app keeps the link up on its own until disconnect() is called.
 * The Pi only advertises and waits (it can't connect to the phone), so the phone does all reconnecting:
 *  - link drops (helmet off, Pi bluetoothd restart / adapter reset, knob mode 2 = no-nav mode):
 *    background autoConnect to the saved Pi address. Cheap, no timeout, connects as soon as the Pi
 *    advertises again (e.g. when the knob is turned back to mode 0/1).
 *  - not back after FIRST_RETRY_MS: also scan for the nav service, in case the Pi's address changed or
 *    autoConnect stalled. Repeats with backoff up to MAX_RETRY_MS while autoConnect keeps waiting.
 *  - first connect / scan finds nothing: keeps retrying with the same backoff instead of giving up
 *  - connected but setup (MTU / service discovery) stuck for SETUP_TIMEOUT_MS: drop and retry
 *  - nav service missing (Pi still re-registering its GATT server after a reset): retry, keep the Pi
 *  - phone Bluetooth turned off: pauses; turned back on: reconnects
 *  - writes keep failing while "connected": drop and retry
 *
 * HEARTBEAT: the Pi marks nav stale after 5s without a packet (phone_packet.py STALE_TIMEOUT) and
 * kicks a connected phone that's been silent for 15s (ble_watchdog.py PHONE_STALE_S) so the app
 * reconnects. So while connected the last packet is re-sent every HEARTBEAT_MS, also with no route
 * (TURN_NONE). A healthy link is then never kicked, and a link that's "connected" but broken (writes
 * going nowhere) gets kicked by the Pi and repaired by the reconnect logic above.
 *
 * Threading: GATT and scan callbacks are delivered on the main thread (handler), and send() hops to
 * it if called from elsewhere, so all link state below is only touched on the main thread.
 */
@SuppressLint("MissingPermission")
class HudBle(context: Context) {
    enum class State { DISCONNECTED, NO_PERMISSION, BLUETOOTH_OFF, SCANNING, NOT_FOUND, CONNECTING, CONNECTED }

    private val appContext = context.applicationContext
    private val adapter = appContext.getSystemService(BluetoothManager::class.java)?.adapter
    private val prefs = appContext.getSharedPreferences("hud_ble", Context.MODE_PRIVATE)
    private val handler = Handler(Looper.getMainLooper())

    private val _state = MutableStateFlow(State.DISCONNECTED)
    val state: StateFlow<State> = _state

    private var gatt: BluetoothGatt? = null
    private var navChar: BluetoothGattCharacteristic? = null
    private var mtu = DEFAULT_MTU
    private var wantConnected = false
    private var scanning = false
    private var retryDelayMs = FIRST_RETRY_MS
    private var writeFailures = 0

    // last nav packet the app sent, re-sent as the heartbeat and right after every (re)connect
    private data class Cue(val turn: Int, val dist: Int, val street: String, val remaining: Int)
    private var lastCue = Cue(NavPacket.TURN_NONE, 0, "", 0)

    // phone GPS speed (PhoneSpeed), added to every packet while it's fresh
    private var speedCms: Int? = null
    private var speedAtMs = 0L

    val savedAddress: String? get() = prefs.getString(KEY_ADDRESS, null)

    fun connect() {
        if (!hasPermission()) {
            _state.value = State.NO_PERMISSION
            return
        }
        wantConnected = true
        retryDelayMs = FIRST_RETRY_MS
        cancelTimers()
        stopScan()
        if (adapter == null || !adapter.isEnabled) {
            _state.value = State.BLUETOOTH_OFF   // adapterReceiver connects once Bluetooth is on
            return
        }
        val saved = savedAddress
        if (saved != null) connectTo(adapter.getRemoteDevice(saved), autoConnect = false) else startScan()
    }

    private fun hasPermission(): Boolean {
        val needed = if (Build.VERSION.SDK_INT >= 31) {
            listOf(Manifest.permission.BLUETOOTH_SCAN, Manifest.permission.BLUETOOTH_CONNECT)
        } else {
            listOf(Manifest.permission.ACCESS_FINE_LOCATION)
        }
        return needed.all {
            ContextCompat.checkSelfPermission(appContext, it) == PackageManager.PERMISSION_GRANTED
        }
    }

    fun disconnect() {
        wantConnected = false
        cancelTimers()
        stopScan()
        closeGatt()
        _state.value = State.DISCONNECTED
    }

    // forget the saved pi so next connect() scans again
    fun forget() {
        disconnect()
        prefs.edit().remove(KEY_ADDRESS).apply()
    }

    /**
     * - sends one nav packet, write without response, and remembers it for the heartbeat
     * - street name is shortened if the negotiated MTU is too small for the full packet
     * - safe to call while disconnected: the packet is sent as soon as the link is back
     * - returns false if not connected or the write was rejected
     */
    fun send(turn: Int, dist: Int, street: String, remaining: Int = 0): Boolean {
        if (Looper.myLooper() != Looper.getMainLooper()) {
            handler.post { send(turn, dist, street, remaining) }
            return true
        }
        lastCue = Cue(turn, dist, street, remaining)
        return writeCue(lastCue)
    }

    /**
     * - new phone GPS speed (m/s), sent right away with the last nav cue
     * - null = no speed (feature off), packets go back to the old format
     */
    fun sendSpeed(mps: Float?) {
        if (Looper.myLooper() != Looper.getMainLooper()) {
            handler.post { sendSpeed(mps) }
            return
        }
        speedCms = mps?.let { Math.round(it * 100) }
        speedAtMs = SystemClock.elapsedRealtime()
        writeCue(lastCue)
    }

    private fun writeCue(cue: Cue): Boolean {
        val g = gatt ?: return false
        val c = navChar ?: return false
        // old speed (GPS lost) isn't sent, so the Pi stops using it
        val speed = speedCms?.takeIf { SystemClock.elapsedRealtime() - speedAtMs < SPEED_STALE_MS }
        val speedBytes = if (speed != null) NavPacket.SPEED_SIZE else 0
        val maxName = mtu - ATT_OVERHEAD - NavPacket.HEADER_SIZE - speedBytes
        val packet = NavPacket.pack(cue.turn, cue.dist, cue.street, cue.remaining, maxName, speed)

        val ok = if (Build.VERSION.SDK_INT >= 33) {
            g.writeCharacteristic(c, packet, BluetoothGattCharacteristic.WRITE_TYPE_NO_RESPONSE) ==
                BluetoothStatusCodes.SUCCESS
        } else {
            c.writeType = BluetoothGattCharacteristic.WRITE_TYPE_NO_RESPONSE
            @Suppress("DEPRECATION")
            c.value = packet
            @Suppress("DEPRECATION")
            g.writeCharacteristic(c)
        }

        if (ok) {
            writeFailures = 0
        } else if (++writeFailures >= MAX_WRITE_FAILURES) {
            reconnect("$writeFailures writes failed in a row")
        }
        return ok
    }

    // ---------------- reconnect logic ----------------

    // the link is gone or broken: clean up, then autoConnect to the saved Pi and schedule a scan fallback
    private fun reconnect(reason: String, delayMs: Long = RECONNECT_DELAY_MS) {
        Log.i(TAG, "reconnecting in ${delayMs}ms: $reason")
        cancelTimers()
        stopScan()
        closeGatt()
        if (!wantConnected) {
            _state.value = State.DISCONNECTED
            return
        }
        _state.value = State.CONNECTING
        handler.postDelayed(reconnectNow, delayMs)
    }

    private val reconnectNow = Runnable {
        if (!wantConnected) return@Runnable
        if (adapter == null || !adapter.isEnabled) {
            _state.value = State.BLUETOOTH_OFF   // adapterReceiver resumes when it's back on
            return@Runnable
        }
        val saved = savedAddress
        if (saved == null) {
            startScan()
            return@Runnable
        }
        // waits in the background until the Pi advertises again, no timeout
        connectTo(adapter.getRemoteDevice(saved), autoConnect = true)
        handler.postDelayed(rescan, retryDelayMs)
    }

    // fallback while autoConnect waits: look for the nav service in case the Pi's address changed
    private val rescan = Runnable {
        if (!wantConnected || _state.value == State.CONNECTED) return@Runnable
        retryDelayMs = (retryDelayMs * 2).coerceAtMost(MAX_RETRY_MS)
        startScan()
    }

    // connected at the link level but MTU / service discovery never finished
    private val setupTimeout = Runnable { reconnect("setup timed out") }

    private val heartbeat = object : Runnable {
        override fun run() {
            if (_state.value != State.CONNECTED) return
            writeCue(lastCue)
            handler.postDelayed(this, HEARTBEAT_MS)
        }
    }

    private fun cancelTimers() {
        handler.removeCallbacks(reconnectNow)
        handler.removeCallbacks(rescan)
        handler.removeCallbacks(setupTimeout)
        handler.removeCallbacks(heartbeat)
        handler.removeCallbacks(scanTimeout)
    }

    private val adapterReceiver = object : BroadcastReceiver() {
        override fun onReceive(c: Context, intent: Intent) {
            when (intent.getIntExtra(BluetoothAdapter.EXTRA_STATE, BluetoothAdapter.ERROR)) {
                BluetoothAdapter.STATE_OFF -> if (wantConnected) {
                    cancelTimers()
                    stopScan()
                    closeGatt()
                    _state.value = State.BLUETOOTH_OFF
                }
                BluetoothAdapter.STATE_ON -> if (wantConnected) {
                    retryDelayMs = FIRST_RETRY_MS
                    reconnect("Bluetooth turned back on")
                }
            }
        }
    }

    // must come after adapterReceiver is declared, otherwise it's still null here
    init {
        // phone Bluetooth switched off/on. App-scoped object, so registered for the app's lifetime.
        ContextCompat.registerReceiver(
            appContext, adapterReceiver, IntentFilter(BluetoothAdapter.ACTION_STATE_CHANGED),
            ContextCompat.RECEIVER_NOT_EXPORTED,
        )
    }

    // ---------------- scan ----------------

    private fun startScan() {
        val scanner = adapter?.bluetoothLeScanner ?: return
        if (scanning) return
        val filter = ScanFilter.Builder().setServiceUuid(ParcelUuid(NavPacket.SERVICE_UUID)).build()
        val settings = ScanSettings.Builder().setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY).build()
        scanning = true
        // a pending autoConnect keeps waiting during the scan, whichever finds the Pi first wins
        if (gatt == null) _state.value = State.SCANNING
        scanner.startScan(listOf(filter), settings, scanCallback)
        handler.postDelayed(scanTimeout, SCAN_TIMEOUT_MS)
    }

    private fun stopScan() {
        handler.removeCallbacks(scanTimeout)
        if (scanning) {
            scanning = false
            adapter?.bluetoothLeScanner?.stopScan(scanCallback)
        }
    }

    private val scanTimeout = Runnable {
        stopScan()
        if (!wantConnected || _state.value == State.CONNECTED) return@Runnable
        // not found this time: keep trying (autoConnect, if any, is still waiting)
        if (gatt == null) _state.value = State.NOT_FOUND
        handler.postDelayed(rescan, retryDelayMs)
    }

    private val scanCallback = object : ScanCallback() {
        override fun onScanResult(callbackType: Int, result: ScanResult) {
            if (!scanning) return
            stopScan()
            connectTo(result.device, autoConnect = false)
        }

        override fun onScanFailed(errorCode: Int) {
            // e.g. scanning too often (Android allows ~5 scan starts per 30s), try again later
            Log.w(TAG, "scan failed $errorCode")
            stopScan()
            if (wantConnected) {
                if (gatt == null) _state.value = State.NOT_FOUND
                handler.postDelayed(rescan, retryDelayMs)
            }
        }
    }

    // ---------------- GATT ----------------

    // autoConnect = true waits in the background until the Pi shows up again (used for reconnects)
    private fun connectTo(device: BluetoothDevice, autoConnect: Boolean) {
        closeGatt()
        _state.value = State.CONNECTING
        // callbacks on the main thread (handler), so they never race with the rest of this class
        gatt = device.connectGatt(
            appContext, autoConnect, gattCallback, BluetoothDevice.TRANSPORT_LE,
            BluetoothDevice.PHY_LE_1M_MASK, handler,
        )
    }

    private fun closeGatt() {
        handler.removeCallbacks(heartbeat)
        navChar = null
        mtu = DEFAULT_MTU
        gatt?.close()
        gatt = null
    }

    private val gattCallback = object : BluetoothGattCallback() {
        override fun onConnectionStateChange(g: BluetoothGatt, status: Int, newState: Int) {
            if (g !== gatt) return   // late callback from a connection we already closed
            if (newState == BluetoothProfile.STATE_CONNECTED) {
                // found by autoConnect: the scan fallback isn't needed anymore
                handler.removeCallbacks(rescan)
                stopScan()
                handler.postDelayed(setupTimeout, SETUP_TIMEOUT_MS)
                g.requestMtu(REQUESTED_MTU)
                return
            }
            if (newState == BluetoothProfile.STATE_DISCONNECTED) {
                Log.i(TAG, "disconnected, status $status")
                if (wantConnected) reconnect("disconnected, status $status") else disconnect()
            }
        }

        override fun onMtuChanged(g: BluetoothGatt, newMtu: Int, status: Int) {
            if (g !== gatt) return
            if (status == BluetoothGatt.GATT_SUCCESS) mtu = newMtu
            g.discoverServices()
        }

        override fun onServicesDiscovered(g: BluetoothGatt, status: Int) {
            if (g !== gatt) return
            val c = g.getService(NavPacket.SERVICE_UUID)?.getCharacteristic(NavPacket.CHAR_UUID)
            if (status != BluetoothGatt.GATT_SUCCESS || c == null) {
                // usually the Pi is still re-registering its GATT server after a Bluetooth reset:
                // keep the saved address and retry with backoff instead of giving up
                Log.w(TAG, "nav service not found on ${g.device.address}, retrying")
                retryDelayMs = (retryDelayMs * 2).coerceAtMost(MAX_RETRY_MS)
                reconnect("nav service not found", delayMs = retryDelayMs)
                return
            }
            handler.removeCallbacks(setupTimeout)
            navChar = c
            writeFailures = 0
            retryDelayMs = FIRST_RETRY_MS
            prefs.edit().putString(KEY_ADDRESS, g.device.address).apply()
            _state.value = State.CONNECTED
            // send the current turn right away (the HUD shouldn't wait for the next nav update),
            // then keep re-sending it so the Pi never sees the phone go silent
            writeCue(lastCue)
            handler.removeCallbacks(heartbeat)
            handler.postDelayed(heartbeat, HEARTBEAT_MS)
        }

        // Android 12+: the Pi's GATT database changed (server re-registered) while still connected
        override fun onServiceChanged(g: BluetoothGatt) {
            if (g !== gatt) return
            navChar = null
            handler.removeCallbacks(heartbeat)
            _state.value = State.CONNECTING
            handler.postDelayed(setupTimeout, SETUP_TIMEOUT_MS)
            g.discoverServices()
        }
    }

    companion object {
        private const val TAG = "HudBle"
        private const val KEY_ADDRESS = "helmet_address"
        private const val SCAN_TIMEOUT_MS = 15_000L
        private const val DEFAULT_MTU = 23
        private const val REQUESTED_MTU = 64
        private const val ATT_OVERHEAD = 3

        // must stay well under the Pi's 5s nav stale timeout (pi_integration/phone_packet.py STALE_TIMEOUT)
        private const val HEARTBEAT_MS = 2_000L
        private const val RECONNECT_DELAY_MS = 1_000L     // pause after a drop before reconnecting
        private const val FIRST_RETRY_MS = 10_000L        // first scan fallback / retry backoff
        private const val MAX_RETRY_MS = 60_000L          // backoff cap (scans cost battery)
        private const val SETUP_TIMEOUT_MS = 15_000L      // connected -> MTU + services must finish in this
        private const val MAX_WRITE_FAILURES = 3          // failed writes in a row -> treat link as broken
        private const val SPEED_STALE_MS = 3_000L         // no new GPS speed this long -> stop sending it
    }
}
