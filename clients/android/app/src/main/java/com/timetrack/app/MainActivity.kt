package com.timetrack.app

import android.Manifest
import android.app.Activity
import android.app.AppOpsManager
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import java.net.HttpURLConnection
import java.net.URL
import org.json.JSONObject

class MainActivity : Activity() {
    private val preferences by lazy { getSharedPreferences("timetrack", Context.MODE_PRIVATE) }
    private lateinit var serverInput: EditText
    private lateinit var nameInput: EditText
    private lateinit var pairingInput: EditText
    private lateinit var statusText: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val padding = (20 * resources.displayMetrics.density).toInt()
        val layout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(padding, padding, padding, padding)
        }
        serverInput = field("Server URL", "http://192.168.1.10:8000").also(layout::addView)
        serverInput.setText(preferences.getString("server", ""))
        nameInput = field("Device name", Build.MODEL).also(layout::addView)
        nameInput.setText(preferences.getString("name", Build.MODEL))
        pairingInput = field("Pairing token (first setup only)", "").also(layout::addView)
        statusText = TextView(this).also(layout::addView)
        layout.addView(button("Register / save settings") { register() })
        layout.addView(button("Grant Usage Access") {
            startActivity(Intent(Settings.ACTION_USAGE_ACCESS_SETTINGS))
        })
        layout.addView(button("Enable app blocker") {
            startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
        })
        layout.addView(button("Start tracking") { startTracking() })
        layout.addView(button("Stop tracking") {
            stopService(Intent(this, TrackingService::class.java))
            statusText.text = "Tracking stopped."
        })
        setContentView(layout)
        statusText.text = if (preferences.contains("device_token")) {
            "Device is paired. Grant access and start tracking."
        } else {
            "Pair this device with the central server to begin."
        }
    }

    private fun field(label: String, hint: String): EditText =
        EditText(this).apply {
            this.hint = "$label — $hint"
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            )
        }

    private fun button(label: String, action: () -> Unit) =
        Button(this).apply {
            text = label
            setOnClickListener { action() }
        }

    private fun register() {
        val server = serverInput.text.toString().trim().trimEnd('/')
        val name = nameInput.text.toString().trim()
        val pairingToken = pairingInput.text.toString().trim()
        if (server.isBlank() || name.isBlank()) {
            statusText.text = "Enter a server URL and device name."
            return
        }
        preferences.edit().putString("server", server).putString("name", name).apply()
        if (preferences.contains("device_token")) {
            statusText.text = "Settings saved. This device is already paired."
            return
        }
        if (pairingToken.isBlank()) {
            statusText.text = "Enter the one-time pairing token."
            return
        }
        Thread {
            try {
                val response = ApiClient.post(
                    "$server/api/devices/register",
                    JSONObject()
                        .put("name", name)
                        .put("platform", "android")
                        .put("pairing_token", pairingToken)
                )
                preferences.edit()
                    .putString("device_token", response.getString("device_token"))
                    .putString("device_id", response.getString("device_id"))
                    .remove("pairing_token")
                    .apply()
                runOnUiThread {
                    pairingInput.text.clear()
                    statusText.text = "Paired. Grant Usage Access and enable the blocker."
                }
            } catch (error: Exception) {
                runOnUiThread { statusText.text = "Pairing failed: ${error.message}" }
            }
        }.start()
    }

    private fun startTracking() {
        if (!preferences.contains("device_token")) {
            statusText.text = "Register this device first."
            return
        }
        if (!hasUsageAccess()) {
            statusText.text = "Usage Access is required to track apps."
            startActivity(Intent(Settings.ACTION_USAGE_ACCESS_SETTINGS))
            return
        }
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != android.content.pm.PackageManager.PERMISSION_GRANTED
        ) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 22)
        }
        try {
            val intent = Intent(this, TrackingService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) startForegroundService(intent)
            else startService(intent)
            statusText.text = "Tracking service started."
        } catch (error: Exception) {
            statusText.text = "Could not start tracking: ${error.message}"
        }
    }

    private fun hasUsageAccess(): Boolean {
        val appOps = getSystemService(APP_OPS_SERVICE) as AppOpsManager
        @Suppress("DEPRECATION")
        val mode = appOps.checkOpNoThrow(
            AppOpsManager.OPSTR_GET_USAGE_STATS,
            android.os.Process.myUid(),
            packageName
        )
        return mode == AppOpsManager.MODE_ALLOWED
    }
}

object ApiClient {
    fun post(url: String, body: JSONObject, token: String? = null): JSONObject =
        request(url, "POST", body, token)

    fun get(url: String, token: String): JSONObject = request(url, "GET", null, token)

    private fun request(url: String, method: String, body: JSONObject?, token: String? = null): JSONObject {
        val connection = URL(url).openConnection() as HttpURLConnection
        try {
            connection.requestMethod = method
            connection.connectTimeout = 8000
            connection.readTimeout = 8000
            connection.setRequestProperty("Content-Type", "application/json")
            if (token != null) connection.setRequestProperty("Authorization", "Bearer $token")
            if (body != null) {
                connection.doOutput = true
                connection.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            }
            val status = connection.responseCode
            val stream = if (status in 200..299) connection.inputStream else connection.errorStream
            val response = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
            if (status !in 200..299) throw IllegalStateException("HTTP $status: $response")
            return if (response.isBlank()) JSONObject() else JSONObject(response)
        } finally {
            connection.disconnect()
        }
    }
}
