package com.bikehud.app

import android.app.Application
import com.bikehud.app.ble.HudBle
import com.bikehud.app.nav.PhoneSpeed

// keeps the ble connection here so the nav service and the screen both use the same one
class BikeHudApp : Application() {
    lateinit var ble: HudBle
        private set
    lateinit var speed: PhoneSpeed
        private set

    override fun onCreate() {
        super.onCreate()
        ble = HudBle(this)
        speed = PhoneSpeed(this, ble)
    }
}
