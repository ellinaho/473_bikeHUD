package com.bikehud.app.nav

import android.app.Activity
import android.location.Location
import android.util.Log
import com.bikehud.app.BikeHudApp
import com.bikehud.app.ble.NavPacket
import com.google.android.libraries.navigation.AudioGuidanceSettings
import com.google.android.libraries.navigation.NavigationApi
import com.google.android.libraries.navigation.Navigator
import com.google.android.libraries.navigation.RoadSnappedLocationProvider
import com.google.android.libraries.navigation.RoutingOptions
import com.google.android.libraries.navigation.SimulationOptions
import com.google.android.libraries.navigation.Waypoint
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow

/**
 * handles the google navigator (start/stop nav, voice, arrival)
 *
 * note on cost: setDestination() in start() is the only thing in the app google charges for.
 * it only runs when you tap Start, only if nothing else is running, only if DailyCap says ok,
 * and it never retries by itself
 */
class NavSession(private val activity: Activity) {
    enum class Phase { LOADING, READY, ROUTING, NAVIGATING, ERROR }

    private val app = activity.application as BikeHudApp
    val cap = DailyCap(activity)

    private val _phase = MutableStateFlow(Phase.LOADING)
    val phase: StateFlow<Phase> = _phase

    private val _message = MutableStateFlow("")
    val message: StateFlow<String> = _message

    private var navigator: Navigator? = null
    private var voiceOn = false

    // nav SDK locations (real or simulated ride) -> phone speed for the helmet
    private val locationListener = RoadSnappedLocationProvider.LocationListener { loc: Location ->
        app.speed.onLocation(loc, fromNav = true)
    }

    // first time this pops up google's terms dialog. location permission has to be granted already
    fun init() {
        if (navigator != null) return
        NavigationApi.getNavigator(activity, object : NavigationApi.NavigatorListener {
            override fun onNavigatorReady(nav: Navigator) {
                navigator = nav
                nav.registerServiceForNavUpdates(activity.packageName, NavUpdatesService::class.java.name, 0)
                nav.addArrivalListener { onArrived() }
                NavigationApi.getRoadSnappedLocationProvider(activity.application)?.addLocationListener(locationListener)
                applyAudio(nav)
                _phase.value = Phase.READY
            }

            override fun onError(errorCode: Int) {
                // NOT_AUTHORIZED usually means api key / key restriction problem
                Log.w(TAG, "navigator error $errorCode")
                _phase.value = Phase.ERROR
                _message.value = "Navigation SDK error $errorCode"
            }
        })
    }

    fun start(lat: Double, lng: Double, title: String, simulate: Boolean) {
        val nav = navigator ?: return
        if (_phase.value != Phase.READY) return  // blocks double taps while routing/navigating
        if (!cap.tryUse()) {
            _message.value = "Daily limit of ${DailyCap.MAX_DESTINATIONS_PER_DAY} routes reached"
            return
        }
        _phase.value = Phase.ROUTING
        _message.value = ""

        val destination = Waypoint.builder().setLatLng(lat, lng).setTitle(title).build()
        val options = RoutingOptions().travelMode(RoutingOptions.TravelMode.CYCLING)

        // this is the one that costs money (1 destination)
        nav.setDestination(destination, options).setOnResultListener { status ->
            if (status == Navigator.RouteStatus.OK) {
                if (simulate) {
                    nav.simulator.simulateLocationsAlongExistingRoute(SimulationOptions().speedMultiplier(1f))
                }
                nav.startGuidance()
                _phase.value = Phase.NAVIGATING
            } else {
                // don't retry, make the user tap Start again
                _phase.value = Phase.READY
                _message.value = "Route failed: $status"
            }
        }
    }

    // google talks by default, we mute it unless the user turns voice on (helmet shows turns anyway)
    fun setVoice(on: Boolean) {
        voiceOn = on
        navigator?.let { applyAudio(it) }
    }

    private fun applyAudio(nav: Navigator) {
        val mode = if (voiceOn) {
            AudioGuidanceSettings.GuidanceMode.VOICE_ALERTS_AND_GUIDANCE
        } else {
            AudioGuidanceSettings.GuidanceMode.SILENT
        }
        nav.setAudioGuidanceSettings(
            AudioGuidanceSettings.builder().setGuidanceMode(mode).setVibrationEnabled(false).build()
        )
    }

    fun stop() {
        val nav = navigator ?: return
        nav.stopGuidance()
        nav.clearDestinations()
        nav.simulator.unsetUserLocation()
        _phase.value = Phase.READY
        HudFeed.publish(app, HudCue.NONE)
    }

    private fun onArrived() {
        val nav = navigator ?: return
        HudFeed.publish(app, HudCue(NavPacket.TURN_ARRIVE, 0, "", 0))
        nav.stopGuidance()
        nav.clearDestinations()
        nav.simulator.unsetUserLocation()
        _phase.value = Phase.READY
        _message.value = "Arrived"
    }

    fun cleanup() {
        NavigationApi.getRoadSnappedLocationProvider(activity.application)?.removeLocationListener(locationListener)
        navigator?.let {
            it.stopGuidance()
            it.unregisterServiceForNavUpdates()
            it.cleanup()
        }
        navigator = null
    }

    companion object {
        private const val TAG = "NavSession"
    }
}
