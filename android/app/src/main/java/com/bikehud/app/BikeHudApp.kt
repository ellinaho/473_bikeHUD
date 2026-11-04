package com.bikehud.app

import android.app.Application
import com.bikehud.app.ble.HudBle

// keeps the ble connection here so the nav service and the screen both use the same one
class BikeHudApp : Application() {
    lateinit var ble: HudBle
        private set

    override fun onCreate() {
        super.onCreate()
        ble = HudBle(this)
    }
}
