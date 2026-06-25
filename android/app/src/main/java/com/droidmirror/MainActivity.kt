package com.droidmirror

import android.content.Intent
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

        btnStart.setOnClickListener {
            capturePermission.launch(mediaProjectionManager.createScreenCaptureIntent())
        }

        btnStop.setOnClickListener {
            stopService(Intent(this, ScreenCaptureService::class.java))
            tvStatus.text = "停止"
        }
    }

    private fun launchCaptureService(resultCode: Int, data: Intent) {
        val fps = if (rgFrameRate.checkedRadioButtonId == R.id.rb60fps) 60 else 30
        val intent = Intent(this, ScreenCaptureService::class.java).apply {
            putExtra(ScreenCaptureService.EXTRA_RESULT_CODE, resultCode)
            putExtra(ScreenCaptureService.EXTRA_DATA, data)
            putExtra(ScreenCaptureService.EXTRA_FPS, fps)
        }
        startForegroundService(intent)
        tvStatus.text = "PCからの接続待ち... (${fps}fps)"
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
}
