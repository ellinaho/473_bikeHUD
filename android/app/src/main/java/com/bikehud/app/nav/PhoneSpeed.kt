package com.bikehud.app.nav

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Looper
import android.os.SystemClock
import androidx.core.content.ContextCompat
import com.bikehud.app.ble.HudBle
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow

/**
 * Sends the phone's GPS speed to the helmet, as a backup for the Pi's own GPS.
 * - speed comes from the GPS chip (doppler), so it's ready on every fix, usually once a second
 * - each new speed is sent right away (HudBle.sendSpeed), no route needed
 * - while navigating, the nav SDK's location (NavSession) is used instead, so a simulated
 *   ride sends its simulated speed
 */
class PhoneSpeed(context: Context, private val ble: HudBle) {
    private val appContext = context.applicationContext
    private val locationManager = appContext.getSystemService(LocationManager::class.java)

    private val _on = MutableStateFlow(false)
    val on: StateFlow<Boolean> = _on

    private val _mps = MutableStateFlow<Float?>(null)
    val mps: StateFlow<Float?> = _mps

    private var navLocationAtMs = 0L
    private val gpsListener = LocationListener { onLocation(it, fromNav = false) }

    // returns false if location permission is missing
    @SuppressLint("MissingPermission")
    fun start(): Boolean {
        val granted = ContextCompat.checkSelfPermission(appContext, Manifest.permission.ACCESS_FINE_LOCATION) ==
            PackageManager.PERMISSION_GRANTED
        if (!granted || locationManager == null) return false
        // 0 ms / 0 m = every fix the GPS chip makes
        locationManager.requestLocationUpdates(LocationManager.GPS_PROVIDER, 0L, 0f, gpsListener, Looper.getMainLooper())
        _on.value = true
        return true
    }

    fun stop() {
        locationManager?.removeUpdates(gpsListener)
        _on.value = false
        _mps.value = null
        ble.sendSpeed(null)
    }

    // fromNav = location from the nav SDK (real or simulated ride)
    fun onLocation(location: Location, fromNav: Boolean) {
        if (!_on.value || !location.hasSpeed()) return
        val now = SystemClock.elapsedRealtime()
        if (fromNav) {
            navLocationAtMs = now
        } else if (now - navLocationAtMs < NAV_PRIORITY_MS) {
            return   // navigating: use the nav SDK's speed, not the raw GPS
        }
        _mps.value = location.speed
        ble.sendSpeed(location.speed)
    }

    companion object {
        private const val NAV_PRIORITY_MS = 3_000L
    }
}
