package com.droidmirror

/**
 * App version, shared with the PC receiver through the repository's VERSION
 * file. PC and phone only work together when MAJOR.MINOR match; PATCH may
 * differ. Each side tells the other its version (the phone in its discovery
 * broadcast, the PC in the first line it sends after connecting) and refuses
 * the session on a mismatch.
 */
object AppVersion {
    val name: String = BuildConfig.VERSION_NAME

    /** First line the PC sends after connecting: `DROIDMIRROR_PC|ver=1.4.0`. */
    const val PC_HELLO_PREFIX = "DROIDMIRROR_PC"

    /** (major, minor) of "MAJOR.MINOR[.PATCH]", or null if it is not one. */
    fun majorMinor(version: String?): Pair<Int, Int>? {
        val parts = version?.trim()?.split('.') ?: return null
        if (parts.size < 2) return null
        val major = parts[0].toIntOrNull() ?: return null
        val minor = parts[1].toIntOrNull() ?: return null
        return major to minor
    }

    /** True when [other] is known and shares this app's MAJOR.MINOR. */
    fun isCompatible(other: String?): Boolean {
        val mine = majorMinor(name) ?: return false
        return majorMinor(other) == mine
    }

    /** The PC's version from its first line, or null if it sent none (older PC app). */
    fun parsePcHello(line: String?): String? {
        if (line == null || !line.startsWith(PC_HELLO_PREFIX)) return null
        return line.split('|').drop(1)
            .map { it.split('=', limit = 2) }
            .firstOrNull { it.size == 2 && it[0] == "ver" }
            ?.get(1)?.trim()
            ?.takeIf { it.isNotEmpty() }
    }

    /** For display: "v1.4.0", or 不明 when unknown. */
    fun label(version: String?): String = when {
        version.isNullOrEmpty() -> "不明"
        version[0].isDigit() -> "v$version"
        else -> version
    }

    fun mismatchMessage(pcVersion: String?): String =
        "PCアプリとバージョンが違うため接続できません" +
            "（PC: ${label(pcVersion)} / スマホ: ${label(name)}）。" +
            "両方のアプリを同じバージョンにしてください。"
}

/**
 * Error the capture service ended with, for the screen to show. The service
 * reports it from a background thread; MainActivity shows it while visible
 * and picks up one that happened while it was not.
 */
object CaptureErrors {
    @Volatile
    var last: String? = null
        private set

    @Volatile
    var listener: ((String) -> Unit)? = null

    fun report(message: String) {
        last = message
        listener?.invoke(message)
    }

    fun clear() {
        last = null
    }
}

/** Thrown when the PC that connected runs an incompatible app version. */
class VersionMismatchException(val pcVersion: String?) :
    java.io.IOException("PC version ${pcVersion ?: "unknown"} is incompatible with ${AppVersion.name}")
