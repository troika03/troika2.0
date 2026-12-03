package com.troika.hermes_assistant

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class DeviceControlGateTest {
    private val a = "0123456789abcdef0123456789abcdef"
    private val b = "fedcba9876543210fedcba9876543210"

    @Test
    fun sessionIsBoundToItsIdAndDeadline() {
        var now = 1_000L
        val gate = DeviceControlGate { now }
        assertEquals("action_failed", gate.admit("short", 1000.0))
        assertEquals("action_failed", gate.admit(a.uppercase(), 1000.0))
        assertEquals("session_expired", gate.admit(a, 0.0))
        assertFalse(gate.active)

        assertNull(gate.admit(a, 5000.0))
        assertTrue(gate.active && gate.allows(a) && !gate.allows(b))
        now += 4000
        assertNull("a later command cannot extend the first deadline", gate.admit(a, 600_000.0))
        now += 2000
        assertFalse(gate.allows(a))
        assertEquals("session_expired", gate.admit(a, 600_000.0))
    }

    @Test
    fun localCapBoundsALongServerLifetime() {
        var now = 0L
        val gate = DeviceControlGate { now }
        assertNull(gate.admit(a, 99_999_999.0))
        now += DeviceControlGate.MAX_SESSION_MS.toLong() + 1
        assertFalse(gate.allows(a))
    }

    @Test
    fun ownerStopIsFinalForTheSessionButNotForANewApproval() {
        val gate = DeviceControlGate { 0L }
        assertNull(gate.admit(a, 60_000.0))
        gate.stop()
        assertFalse(gate.active)
        assertEquals("stopped_by_user", gate.admit(a, 60_000.0))
        assertNull(gate.admit(b, 60_000.0))
        gate.end(b)
        assertFalse(gate.active)
    }

    @Test
    fun sensitiveTextIsHiddenAndLongTextBounded() {
        assertEquals("a b c", DeviceControlRules.clean("  a\r\n\tb\u0000 c  "))
        assertEquals(160, DeviceControlRules.clean("я".repeat(500)).length)
        assertEquals(DeviceControlRules.HIDDEN, DeviceControlRules.clean("Карта 4111 1111 1111 1111"))
        assertEquals(DeviceControlRules.HIDDEN, DeviceControlRules.clean("Ваш код подтверждения: 482913"))
        assertEquals("Заказ 4829 готов", DeviceControlRules.clean("Заказ 4829 готов"))
        assertEquals("", DeviceControlRules.clean(null))
    }

    @Test
    fun interactiveElementsSurviveTheLimitInReadingOrder() {
        val texts = (0 until 100).map { DeviceControlItem("text", "t$it", x = it, y = 900) }
        val buttons = (0 until 100).map { DeviceControlItem("button", "b$it", x = 500 - it, y = 100, clickable = true) }
        val (kept, truncated) = DeviceControlRules.rank(texts + buttons)
        assertTrue(truncated)
        assertEquals(DeviceControlRules.MAX_ELEMENTS, kept.size)
        assertEquals(100, kept.count { it.clickable })
        assertEquals("b99", kept.first().text)
        assertEquals("text", kept[100].role)
    }

    @Test
    fun rolesAndBlockedSystemScreens() {
        assertEquals("input", DeviceControlRules.role("android.widget.EditText", true, true, false))
        assertEquals("switch", DeviceControlRules.role("android.widget.Switch", true, false, true))
        assertEquals("checkbox", DeviceControlRules.role("android.widget.CheckBox", true, false, true))
        assertEquals("button", DeviceControlRules.role("android.widget.ImageButton", true, false, false))
        assertEquals("item", DeviceControlRules.role("android.widget.LinearLayout", true, false, false))
        assertEquals("text", DeviceControlRules.role("android.widget.TextView", false, false, false))
        assertTrue(DeviceControlRules.blocked("com.google.android.permissioncontroller"))
        assertFalse(DeviceControlRules.blocked("com.android.chrome"))
        assertFalse(DeviceControlRules.blocked(null))
    }
}
