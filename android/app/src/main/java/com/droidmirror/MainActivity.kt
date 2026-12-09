package com.droidmirror

import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.content.res.ColorStateList
import android.media.projection.MediaProjectionManager
import android.net.wifi.WifiManager
import android.os.Bundle
import android.widget.Button
import android.widget.RadioGroup
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts.StartActivityForResult
import androidx.appcompat.app.AppCompatActivity
import java.net.Inet4Address
import java.net.NetworkInterface

class MainActivity : AppCompatActivity() {

    private lateinit var tvIpAddress: TextView
    private lateinit var tvStatus: TextView
    private lateinit var btnStart: Button
    private lateinit var btnStop: Button
    private lateinit var rgFrameRate: RadioGroup
    private var defaultStatusColors: ColorStateList? = null

    private val prefs: SharedPreferences by lazy {
        getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    }

    private val mediaProjectionManager by lazy {
        getSystemService(MediaProjectionManager::class.java)
    }

    private val capturePermission = registerForActivityResult(StartActivityForResult()) { result ->
        if (result.resultCode == RESULT_OK && result.data != null) {
            launchCaptureService(result.resultCode, result.data!!)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        tvIpAddress = findViewById(R.id.tvIpAddress)
        tvStatus = findViewById(R.id.tvStatus)
        btnStart = findViewById(R.id.btnStart)
        btnStop = findViewById(R.id.btnStop)
        rgFrameRate = findViewById(R.id.rgFrameRate)

        tvIpAddress.text = getLocalIpAddress()
        findViewById<TextView>(R.id.tvVersion).text = AppVersion.label(AppVersion.name)
        defaultStatusColors = tvStatus.textColors

        // Restore the last-used frame rate, then persist it whenever the user
        // switches the radio button.
        val savedFps = prefs.getInt(KEY_FPS, 30)
        rgFrameRate.check(
            when (savedFps) {
                UNLIMITED_FPS -> R.id.rbUnlimited
                60 -> R.id.rb60fps
                else -> R.id.rb30fps
            }
        )
        rgFrameRate.setOnCheckedChangeListener { _, checkedId ->
            prefs.edit().putInt(KEY_FPS, fpsForChecked(checkedId)).apply()
        }

        btnStart.setOnClickListener {
            capturePermission.launch(mediaProjectionManager.createScreenCaptureIntent())
        }

        btnStop.setOnClickListener {
            stopService(Intent(this, ScreenCaptureService::class.java))
            CaptureErrors.clear()
            showStatus("停止")
        }
    }

    override fun onStart() {
        super.onStart()
        // Show a capture error (e.g. version mismatch with the PC) as it
        // happens, or one that happened while this screen was not visible.
        CaptureErrors.listener = { message -> runOnUiThread { showError(message) } }
        CaptureErrors.last?.let { showError(it) }
    }

    override fun onStop() {
        CaptureErrors.listener = null
        super.onStop()
    }

    private fun showStatus(text: String) {
        tvStatus.text = text
        defaultStatusColors?.let { tvStatus.setTextColor(it) }
    }

    private fun showError(message: String) {
        tvStatus.text = message
        tvStatus.setTextColor(ERROR_COLOR)
    }

    private fun launchCaptureService(resultCode: Int, data: Intent) {
        val fps = fpsForChecked(rgFrameRate.checkedRadioButtonId)
        val intent = Intent(this, ScreenCaptureService::class.java).apply {
            putExtra(ScreenCaptureService.EXTRA_RESULT_CODE, resultCode)
            putExtra(ScreenCaptureService.EXTRA_DATA, data)
            putExtra(ScreenCaptureService.EXTRA_FPS, fps)
        }
        CaptureErrors.clear()
        startForegroundService(intent)
        val label = if (fps == UNLIMITED_FPS) "無制限" else "${fps}fps"
        showStatus("PCからの接続待ち... ($label)")
    }

    private fun fpsForChecked(checkedId: Int): Int = when (checkedId) {
        R.id.rbUnlimited -> UNLIMITED_FPS
        R.id.rb60fps -> 60
        else -> 30
    }

    private fun getLocalIpAddress(): String {
        // Prefer the WiFi IP
        val wifi = applicationContext.getSystemService(WifiManager::class.java)
        val wifiIp = wifi?.connectionInfo?.ipAddress ?: 0
        if (wifiIp != 0) {
            return formatIp(wifiIp)
        }
        // Fall back to first non-loopback IPv4
        return try {
            NetworkInterface.getNetworkInterfaces()
                ?.asSequence()
                ?.flatMap { it.inetAddresses.asSequence() }
                ?.firstOrNull { !it.isLoopbackAddress && it is Inet4Address }
                ?.hostAddress ?: "不明"
        } catch (_: Exception) {
            "不明"
        }
    }

    private fun formatIp(ip: Int): String {
        return "%d.%d.%d.%d".format(
            ip and 0xff,
            (ip shr 8) and 0xff,
            (ip shr 16) and 0xff,
            (ip shr 24) and 0xff
        )
    }

    companion object {
        private const val PREFS_NAME = "droidmirror_prefs"
        private const val KEY_FPS = "frame_rate"
        private const val UNLIMITED_FPS = ScreenCaptureService.UNLIMITED_FPS
        private const val ERROR_COLOR = 0xFFD32F2F.toInt()
    }
}
