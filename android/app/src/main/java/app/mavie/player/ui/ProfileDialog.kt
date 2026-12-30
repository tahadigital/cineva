package app.mavie.player.ui

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Add
import androidx.compose.material.icons.outlined.Backspace
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.Edit
import androidx.compose.material.icons.outlined.Lock
import androidx.compose.material.icons.rounded.Check
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import app.mavie.player.data.UserProfile

private val ProfileColorPalette = listOf(
    "#7C3AED" to "Mavie Moru",
    "#06B6D4" to "Okyanus Turkuazı",
    "#34C759" to "Zümrüt Yeşili",
    "#5E5CE6" to "Mor İndigo",
    "#0A84FF" to "Gökyüzü Mavisi",
    "#E11D48" to "Yakut Kırmızısı",
    "#F59E0B" to "Kehribar",
)

private val AgeLimitOptions = listOf(
    18 to "Genel (18+)",
    16 to "16+",
    13 to "13+",
    7 to "Çocuk (7+)",
)

private fun ageBadgeLabel(profile: UserProfile): String = when {
    profile.isKids || profile.ageLimit <= 7 -> "7+ Çocuk"
    profile.ageLimit <= 13 -> "13+"
    profile.ageLimit <= 16 -> "16+"
    else -> "18+"
}

private fun ageBadgeColors(profile: UserProfile): Pair<Color, Color> = when {
    profile.isKids || profile.ageLimit <= 7 -> Color(0x3810B981) to Color(0xFFA7F3D0)
    profile.ageLimit <= 13 -> Color(0x3806B6D4) to Color(0xFFA5F3FC)
    profile.ageLimit <= 16 -> Color(0x38F59E0B) to Color(0xFFFDE68A)
    else -> Color(0x1FFFFFFF) to Color(0xFFCBD5E1)
}

/**
 * Full-screen Netflix-style "Kim izliyor?" profile selection & management gate.
 * Supports D-Pad TV remote navigation (including on-screen PIN keypad), PIN lock,
 * profile creation/editing, and tiered age restrictions (7+, 13+, 16+, 18+).
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun ProfileGateScreen(
    profiles: List<UserProfile>,
    error: String?,
    canDismiss: Boolean,
    onSwitch: (id: String, pin: String) -> Unit,
    onCreate: (name: String, color: String, isKids: Boolean, pin: String, ageLimit: Int) -> Unit,
    onUpdate: (
        id: String,
        name: String?,
        color: String?,
        isKids: Boolean?,
        ageLimit: Int?,
        currentPin: String,
        newPin: String,
        clearPin: Boolean,
    ) -> Unit,
    onDelete: (id: String) -> Unit,
    onDismiss: () -> Unit,
) {
    val isTv = LocalIsTv.current
    var manageMode by remember { mutableStateOf(false) }
    var pinTarget by remember { mutableStateOf<UserProfile?>(null) }
    var showCreateDialog by remember { mutableStateOf(false) }
    var editTarget by remember { mutableStateOf<UserProfile?>(null) }
    val firstProfileFocus = remember { FocusRequester() }

    LaunchedEffect(profiles.size, manageMode) {
        if (isTv && pinTarget == null && !showCreateDialog && editTarget == null) {
            runCatching { firstProfileFocus.requestFocus() }
        }
    }

    Box(
        Modifier
            .fillMaxSize()
            .background(Color(0xFF070911)),
    ) {
        MavieAmbientBackdrop()
        Column(
            modifier = Modifier
                .fillMaxSize()
                .systemBarsPadding()
                .verticalScroll(rememberScrollState())
                .padding(horizontal = if (isTv) 48.dp else 20.dp, vertical = if (isTv) 32.dp else 28.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center,
        ) {
            MavieWordmark(large = isTv)
            Spacer(Modifier.height(if (isTv) 22.dp else 18.dp))
            Text(
                text = if (manageMode) "Profilleri Yönet" else "Kim izliyor?",
                style = if (isTv) MaterialTheme.typography.headlineLarge else MaterialTheme.typography.headlineMedium,
                fontWeight = FontWeight.ExtraBold,
                color = Color.White,
                textAlign = TextAlign.Center,
            )
            Spacer(Modifier.height(6.dp))
            Text(
                text = if (manageMode) {
                    "Düzenlemek istediğin profili seç · Şifre (PIN) ve yaş sınırlaması ayarlayabilirsin."
                } else {
                    "İzleme geçmişi, favoriler ve yaş sınırlamaları her profil için ayrı saklanır."
                },
                style = MaterialTheme.typography.bodyMedium,
                color = MavieMuted,
                textAlign = TextAlign.Center,
                modifier = Modifier.widthIn(max = 560.dp),
            )
            Spacer(Modifier.height(if (isTv) 32.dp else 24.dp))

            FlowRow(
                horizontalArrangement = Arrangement.spacedBy(if (isTv) 24.dp else 14.dp, Alignment.CenterHorizontally),
                verticalArrangement = Arrangement.spacedBy(if (isTv) 22.dp else 16.dp),
                modifier = Modifier.fillMaxWidth().widthIn(max = 920.dp),
            ) {
                profiles.forEachIndexed { idx, profile ->
                    ProfileGateAvatarTile(
                        profile = profile,
                        isTv = isTv,
                        manageMode = manageMode,
                        modifier = if (idx == 0) Modifier.focusRequester(firstProfileFocus) else Modifier,
                        onClick = {
                            if (manageMode) {
                                editTarget = profile
                            } else if (profile.hasPin) {
                                pinTarget = profile
                            } else {
                                onSwitch(profile.id, "")
                            }
                        },
                    )
                }
                AddProfileGateTile(
                    isTv = isTv,
                    onClick = { showCreateDialog = true },
                )
            }

            if (!error.isNullOrBlank() && pinTarget == null && !showCreateDialog && editTarget == null) {
                Spacer(Modifier.height(14.dp))
                Text(error, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
            }

            Spacer(Modifier.height(if (isTv) 32.dp else 24.dp))
            Row(
                horizontalArrangement = Arrangement.spacedBy(12.dp, Alignment.CenterHorizontally),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                MavieGlassPillButton(
                    onClick = { manageMode = !manageMode },
                    modifier = Modifier.heightIn(min = 48.dp),
                    shape = RoundedCornerShape(14.dp),
                ) {
                    Icon(
                        if (manageMode) Icons.Rounded.Check else Icons.Outlined.Edit,
                        contentDescription = null,
                        tint = MavieCyanDot,
                        modifier = Modifier.size(18.dp),
                    )
                    Spacer(Modifier.width(8.dp))
                    Text(if (manageMode) "Bitti" else "Profilleri Yönet", color = Color.White, fontWeight = FontWeight.SemiBold)
                }
                if (canDismiss) {
                    MavieGlassPillButton(
                        onClick = onDismiss,
                        modifier = Modifier.heightIn(min = 48.dp),
                        shape = RoundedCornerShape(14.dp),
                    ) {
                        Text("Kapat", color = Color.White)
                    }
                }
            }
        }
    }

    pinTarget?.let { target ->
        ProfilePinEntryDialog(
            profile = target,
            isTv = isTv,
            error = error,
            onSubmit = { pin -> onSwitch(target.id, pin) },
            onDismiss = { pinTarget = null },
        )
    }

    if (showCreateDialog) {
        ProfileEditorDialog(
            existing = null,
            error = error,
            onSave = { name, color, ageLimit, _, newPin, _ ->
                onCreate(name, color, ageLimit <= 7, newPin, ageLimit)
                showCreateDialog = false
            },
            onDelete = null,
            onDismiss = { showCreateDialog = false },
        )
    }

    editTarget?.let { target ->
        ProfileEditorDialog(
            existing = target,
            error = error,
            onSave = { name, color, ageLimit, currentPin, newPin, clearPin ->
                onUpdate(target.id, name, color, ageLimit <= 7, ageLimit, currentPin, newPin, clearPin)
                editTarget = null
            },
            onDelete = if (target.id != "default") {
                {
                    onDelete(target.id)
                    editTarget = null
                }
            } else null,
            onDismiss = { editTarget = null },
        )
    }
}

@Composable
private fun ProfileGateAvatarTile(
    profile: UserProfile,
    isTv: Boolean,
    manageMode: Boolean,
    modifier: Modifier = Modifier,
    onClick: () -> Unit,
) {
    val avatarSize = if (isTv) 118.dp else 94.dp
    val cardWidth = if (isTv) 156.dp else 128.dp
    val baseColor = runCatching { Color(android.graphics.Color.parseColor(profile.avatarColor)) }.getOrDefault(MaviePurple)
    var focused by remember { mutableStateOf(false) }
    val shape = RoundedCornerShape(22.dp)
    val (badgeBg, badgeFg) = ageBadgeColors(profile)

    Card(
        onClick = onClick,
        shape = shape,
        border = BorderStroke(
            width = if (focused) 2.5.dp else if (profile.active) 1.5.dp else 1.dp,
            brush = if (focused) MavieTvFocusBrush else if (profile.active) Brush.linearGradient(listOf(MavieCyanDot, MaviePurple)) else MavieSpecularBorderBrush,
        ),
        colors = CardDefaults.cardColors(
            containerColor = if (focused) Color(0xCC161F38) else Color(0x66101628),
        ),
        modifier = modifier
            .width(cardWidth)
            .mavieTvFocusable(
                shape = shape,
                showFocusBorder = false,
                addFocusable = false,
                onFocusChange = { focused = it },
            ),
    ) {
        Column(
            modifier = Modifier.fillMaxWidth().padding(horizontal = 10.dp, vertical = 14.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            Box(
                modifier = Modifier
                    .size(avatarSize)
                    .clip(RoundedCornerShape(24.dp))
                    .background(Brush.linearGradient(listOf(baseColor, Color(0xFF1A1740)))),
                contentAlignment = Alignment.Center,
            ) {
                Text(
                    text = profile.name.take(1).uppercase(),
                    color = Color.White,
                    fontSize = if (isTv) 44.sp else 36.sp,
                    fontWeight = FontWeight.ExtraBold,
                )
                if (manageMode) {
                    Box(
                        Modifier
                            .fillMaxSize()
                            .background(Color(0x99060811)),
                        contentAlignment = Alignment.Center,
                    ) {
                        Column(horizontalAlignment = Alignment.CenterHorizontally) {
                            Icon(Icons.Outlined.Edit, contentDescription = "Düzenle", tint = Color.White, modifier = Modifier.size(26.dp))
                            Text("Düzenle", color = Color.White, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                        }
                    }
                }
            }
            Text(
                text = profile.name,
                color = Color.White,
                fontWeight = FontWeight.Bold,
                fontSize = if (isTv) 16.sp else 14.sp,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
                textAlign = TextAlign.Center,
            )
            Row(
                horizontalArrangement = Arrangement.spacedBy(6.dp, Alignment.CenterHorizontally),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Box(
                    Modifier
                        .clip(RoundedCornerShape(999.dp))
                        .background(badgeBg)
                        .padding(horizontal = 8.dp, vertical = 2.dp),
                ) {
                    Text(ageBadgeLabel(profile), color = badgeFg, fontSize = 10.sp, fontWeight = FontWeight.Bold)
                }
                if (profile.hasPin) {
                    Icon(Icons.Outlined.Lock, contentDescription = "PIN Korumalı", tint = MavieCyanDot, modifier = Modifier.size(14.dp))
                }
            }
        }
    }
}

@Composable
private fun AddProfileGateTile(isTv: Boolean, onClick: () -> Unit) {
    val avatarSize = if (isTv) 118.dp else 94.dp
    val cardWidth = if (isTv) 156.dp else 128.dp
    var focused by remember { mutableStateOf(false) }
    val shape = RoundedCornerShape(22.dp)

    Card(
        onClick = onClick,
        shape = shape,
        border = BorderStroke(
            width = if (focused) 2.5.dp else 1.dp,
            brush = if (focused) MavieTvFocusBrush else MavieSpecularBorderBrush,
        ),
        colors = CardDefaults.cardColors(
            containerColor = if (focused) Color(0xCC161F38) else Color(0x44101628),
        ),
        modifier = Modifier
            .width(cardWidth)
            .mavieTvFocusable(shape = shape, showFocusBorder = false, addFocusable = false, onFocusChange = { focused = it }),
    ) {
        Column(
            modifier = Modifier.fillMaxWidth().padding(horizontal = 10.dp, vertical = 14.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            Box(
                modifier = Modifier
                    .size(avatarSize)
                    .clip(RoundedCornerShape(24.dp))
                    .background(Color(0x18FFFFFF))
                    .border(1.5.dp, Color.White.copy(alpha = 0.24f), RoundedCornerShape(24.dp)),
                contentAlignment = Alignment.Center,
            ) {
                Icon(Icons.Outlined.Add, contentDescription = "Profil Ekle", tint = Color.White, modifier = Modifier.size(40.dp))
            }
            Text("Profil Ekle", color = Color.White, fontWeight = FontWeight.SemiBold, fontSize = if (isTv) 16.sp else 14.sp)
            Text("Yeni", color = MavieMuted, fontSize = 10.sp)
        }
    }
}

@Composable
private fun ProfilePinEntryDialog(
    profile: UserProfile,
    isTv: Boolean,
    error: String?,
    onSubmit: (String) -> Unit,
    onDismiss: () -> Unit,
) {
    var pin by remember { mutableStateOf("") }
    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = MavieGlassDialogFill,
        shape = RoundedCornerShape(24.dp),
        titleContentColor = Color.White,
        title = {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Icon(Icons.Outlined.Lock, contentDescription = null, tint = MavieCyanDot, modifier = Modifier.size(20.dp))
                Text("${profile.name} · PIN Gir", fontWeight = FontWeight.Bold)
            }
        },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(12.dp), horizontalAlignment = Alignment.CenterHorizontally) {
                if (isTv) {
                    Text(
                        text = if (pin.isEmpty()) "Kumandadan PIN rakamlarını seç" else "• ".repeat(pin.length).trim(),
                        color = if (pin.isEmpty()) MavieMuted else Color.White,
                        fontSize = if (pin.isEmpty()) 14.sp else 26.sp,
                        fontWeight = FontWeight.Bold,
                        letterSpacing = 4.sp,
                    )
                    val rows = listOf(listOf("1", "2", "3"), listOf("4", "5", "6"), listOf("7", "8", "9"))
                    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        rows.forEach { row ->
                            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                row.forEach { digit ->
                                    MavieGlassPillButton(
                                        onClick = { if (pin.length < 8) pin += digit },
                                        modifier = Modifier.size(width = 72.dp, height = 48.dp),
                                        shape = RoundedCornerShape(12.dp),
                                    ) {
                                        Text(digit, color = Color.White, fontSize = 18.sp, fontWeight = FontWeight.Bold)
                                    }
                                }
                            }
                        }
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            MavieGlassPillButton(
                                onClick = { if (pin.isNotEmpty()) pin = pin.dropLast(1) },
                                modifier = Modifier.size(width = 72.dp, height = 48.dp),
                                shape = RoundedCornerShape(12.dp),
                            ) {
                                Icon(Icons.Outlined.Backspace, contentDescription = "Sil", tint = Color.White, modifier = Modifier.size(18.dp))
                            }
                            MavieGlassPillButton(
                                onClick = { if (pin.length < 8) pin += "0" },
                                modifier = Modifier.size(width = 72.dp, height = 48.dp),
                                shape = RoundedCornerShape(12.dp),
                            ) {
                                Text("0", color = Color.White, fontSize = 18.sp, fontWeight = FontWeight.Bold)
                            }
                            MavieGradientButton(
                                onClick = { onSubmit(pin) },
                                enabled = pin.length >= 4,
                                modifier = Modifier.size(width = 72.dp, height = 48.dp),
                                shape = RoundedCornerShape(12.dp),
                            ) {
                                Text("Aç", color = Color.White, fontWeight = FontWeight.Bold)
                            }
                        }
                    }
                } else {
                    OutlinedTextField(
                        value = pin,
                        onValueChange = { pin = it.filter(Char::isDigit).take(8) },
                        label = { Text("4-8 haneli PIN") },
                        visualTransformation = PasswordVisualTransformation(),
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword),
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
                if (!error.isNullOrBlank()) {
                    Text(error, color = MaterialTheme.colorScheme.error, fontSize = 12.sp)
                }
            }
        },
        confirmButton = {
            if (!isTv) {
                MavieGradientButton(
                    onClick = { onSubmit(pin) },
                    enabled = pin.length >= 4,
                    modifier = Modifier.heightIn(min = 48.dp),
                    shape = RoundedCornerShape(14.dp),
                ) { Text("Giriş Yap", color = Color.White) }
            }
        },
        dismissButton = {
            TextButton(
                onClick = onDismiss,
                modifier = Modifier.heightIn(min = 48.dp).mavieTvFocusable(shape = RoundedCornerShape(12.dp), addFocusable = false),
            ) { Text("Vazgeç", color = Color.White) }
        },
    )
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun ProfileEditorDialog(
    existing: UserProfile?,
    error: String?,
    onSave: (name: String, color: String, ageLimit: Int, currentPin: String, newPin: String, clearPin: Boolean) -> Unit,
    onDelete: (() -> Unit)?,
    onDismiss: () -> Unit,
) {
    var name by remember(existing) { mutableStateOf(existing?.name.orEmpty()) }
    var selectedColor by remember(existing) { mutableStateOf(existing?.avatarColor ?: ProfileColorPalette.first().first) }
    var selectedAge by remember(existing) { mutableIntStateOf(existing?.ageLimit ?: 18) }
    var currentPin by remember(existing) { mutableStateOf("") }
    var newPin by remember(existing) { mutableStateOf("") }
    var clearPin by remember(existing) { mutableStateOf(false) }

    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = MavieGlassDialogFill,
        shape = RoundedCornerShape(24.dp),
        titleContentColor = Color.White,
        title = { Text(if (existing == null) "Yeni Profil Ekle" else "Profili Düzenle", fontWeight = FontWeight.Bold) },
        text = {
            Column(
                Modifier.fillMaxWidth().verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                OutlinedTextField(
                    value = name,
                    onValueChange = { name = it.take(40) },
                    label = { Text("Profil adı") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                Text("Yaş Sınırlaması", color = Color.White, fontWeight = FontWeight.SemiBold, fontSize = 13.sp)
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    AgeLimitOptions.forEach { (age, label) ->
                        MavieFilterChip(
                            selected = selectedAge == age,
                            onClick = { selectedAge = age },
                            label = { Text(label) },
                        )
                    }
                }
                Text(
                    text = when (selectedAge) {
                        7 -> "Çocuk (7+): +18, +16, +13, korku, gerilim ve suç içerikleri gizlenir."
                        13 -> "13+: +18, +16 ve korku içerikleri gizlenir."
                        16 -> "16+: +18 yetişkin ve erotik içerikler gizlenir."
                        else -> "Genel (18+): Tüm kütüphane kısıtlamasız görünür."
                    },
                    color = MavieMuted,
                    fontSize = 11.sp,
                )
                if (existing?.hasPin == true) {
                    OutlinedTextField(
                        value = currentPin,
                        onValueChange = { currentPin = it.filter(Char::isDigit).take(8) },
                        label = { Text("Mevcut PIN (değişiklik için gerekli)") },
                        visualTransformation = PasswordVisualTransformation(),
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword),
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
                OutlinedTextField(
                    value = newPin,
                    onValueChange = { newPin = it.filter(Char::isDigit).take(8); if (newPin.isNotEmpty()) clearPin = false },
                    label = { Text(if (existing?.hasPin == true) "Yeni PIN (boş = değişmez)" else "PIN şifresi (isteğe bağlı, 4-8 rakam)") },
                    visualTransformation = PasswordVisualTransformation(),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword),
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                if (existing?.hasPin == true) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .heightIn(min = 48.dp)
                            .mavieTvFocusable(shape = RoundedCornerShape(10.dp), addFocusable = false)
                            .clip(RoundedCornerShape(10.dp))
                            .toggleable(value = clearPin, role = Role.Checkbox, onValueChange = { clearPin = it; if (it) newPin = "" })
                            .padding(horizontal = 4.dp),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        Checkbox(checked = clearPin, onCheckedChange = null)
                        Text("Bu profilin PIN şifresini kaldır", color = Color.White, fontSize = 12.sp)
                    }
                }
                Text("Profil Rengi", color = Color.White, fontWeight = FontWeight.SemiBold, fontSize = 13.sp)
                FlowRow(horizontalArrangement = Arrangement.spacedBy(4.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    ProfileColorPalette.forEach { (hex, colorName) ->
                        val c = runCatching { Color(android.graphics.Color.parseColor(hex)) }.getOrDefault(MaviePurple)
                        val selected = selectedColor.equals(hex, ignoreCase = true)
                        Box(
                            modifier = Modifier
                                .size(48.dp)
                                .mavieTvFocusable(shape = CircleShape, addFocusable = false)
                                .clip(CircleShape)
                                .selectable(selected = selected, role = Role.RadioButton, onClick = { selectedColor = hex })
                                .semantics { contentDescription = "Profil rengi: $colorName" },
                            contentAlignment = Alignment.Center,
                        ) {
                            Box(
                                modifier = Modifier
                                    .size(30.dp)
                                    .clip(CircleShape)
                                    .background(c)
                                    .border(2.dp, if (selected) Color.White else Color.Transparent, CircleShape),
                                contentAlignment = Alignment.Center,
                            ) {
                                if (selected) Icon(Icons.Rounded.Check, contentDescription = null, tint = Color.White, modifier = Modifier.size(16.dp))
                            }
                        }
                    }
                }
                if (onDelete != null) {
                    TextButton(
                        onClick = onDelete,
                        modifier = Modifier.heightIn(min = 48.dp).mavieTvFocusable(shape = RoundedCornerShape(12.dp), addFocusable = false),
                    ) {
                        Icon(Icons.Outlined.Delete, contentDescription = null, tint = MaterialTheme.colorScheme.error, modifier = Modifier.size(18.dp))
                        Spacer(Modifier.width(6.dp))
                        Text("Profili Sil", color = MaterialTheme.colorScheme.error)
                    }
                }
                if (!error.isNullOrBlank()) {
                    Text(error, color = MaterialTheme.colorScheme.error, fontSize = 12.sp)
                }
            }
        },
        confirmButton = {
            val pinValid = newPin.isEmpty() || newPin.length in 4..8
            val currentPinOk = existing?.hasPin != true || currentPin.length in 4..8
            MavieGradientButton(
                onClick = { onSave(name.trim(), selectedColor, selectedAge, currentPin, newPin, clearPin) },
                enabled = name.isNotBlank() && pinValid && currentPinOk,
                modifier = Modifier.heightIn(min = 48.dp),
                shape = RoundedCornerShape(14.dp),
            ) { Text(if (existing == null) "Oluştur" else "Kaydet", color = Color.White) }
        },
        dismissButton = {
            TextButton(
                onClick = onDismiss,
                modifier = Modifier.heightIn(min = 48.dp).mavieTvFocusable(shape = RoundedCornerShape(12.dp), addFocusable = false),
            ) { Text("Vazgeç", color = Color.White) }
        },
    )
}

/** Compatibility dialog retained for UI tests and quick compact profile switching. */
@Composable
fun ProfilePickerDialog(
    profiles: List<UserProfile>,
    error: String?,
    onSwitch: (id: String, pin: String) -> Unit,
    onCreate: (name: String, color: String, isKids: Boolean, pin: String) -> Unit,
    onDelete: (id: String) -> Unit,
    onDismiss: () -> Unit,
) {
    var pinTarget by remember { mutableStateOf<UserProfile?>(null) }
    var pinInput by remember { mutableStateOf("") }
    var newName by remember { mutableStateOf("") }
    var newPin by remember { mutableStateOf("") }
    var newIsKids by remember { mutableStateOf(false) }
    var selectedColor by remember { mutableStateOf(ProfileColorPalette.first().first) }

    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = MavieGlassDialogFill,
        shape = RoundedCornerShape(24.dp),
        titleContentColor = Color.White,
        title = { Text("Profiller", fontWeight = FontWeight.Bold) },
        text = {
            Column(Modifier.fillMaxWidth().verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                Text("Her profilin favorileri, izleme geçmişi ve listeleri ayrı tutulur.", color = MavieMuted, fontSize = 12.sp)
                profiles.forEach { profile ->
                    val badgeColor = runCatching { Color(android.graphics.Color.parseColor(profile.avatarColor)) }.getOrDefault(MaviePurple)
                    val tileShape = RoundedCornerShape(16.dp)
                    Card(
                        onClick = {
                            if (profile.hasPin && !profile.active) { pinTarget = profile; pinInput = "" }
                            else onSwitch(profile.id, "")
                        },
                        shape = tileShape,
                        border = BorderStroke(if (profile.active) 2.5.dp else 1.dp, if (profile.active) MavieTvFocusBrush else MavieSpecularBorderBrush),
                        colors = CardDefaults.cardColors(containerColor = Color(0xB8141B2E)),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Row(
                            Modifier.fillMaxWidth().heightIn(min = 56.dp).padding(horizontal = 10.dp, vertical = 6.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(10.dp),
                        ) {
                            Box(Modifier.size(36.dp).clip(CircleShape).background(badgeColor), contentAlignment = Alignment.Center) {
                                Text(profile.name.take(1).uppercase(), color = Color.White, fontWeight = FontWeight.Bold)
                            }
                            Column(Modifier.weight(1f)) {
                                Text(profile.name, color = Color.White, fontWeight = FontWeight.SemiBold, fontSize = 14.sp)
                                Text(ageBadgeLabel(profile), color = MavieMuted, fontSize = 11.sp)
                            }
                            if (profile.hasPin) Icon(Icons.Outlined.Lock, "PIN Korumalı", tint = MavieMuted, modifier = Modifier.size(16.dp))
                            if (profile.id != "default") {
                                IconButton(onClick = { onDelete(profile.id) }, modifier = Modifier.size(48.dp)) {
                                    Icon(Icons.Outlined.Delete, "${profile.name} profilini sil", tint = MavieMuted, modifier = Modifier.size(20.dp))
                                }
                            }
                        }
                    }
                }
                pinTarget?.let { target ->
                    HorizontalDivider(color = Color.White.copy(alpha = .12f))
                    Text("${target.name} için PIN gir", color = Color.White, fontSize = 13.sp, fontWeight = FontWeight.SemiBold)
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                        OutlinedTextField(
                            value = pinInput,
                            onValueChange = { pinInput = it.filter(Char::isDigit).take(8) },
                            label = { Text("PIN") },
                            visualTransformation = PasswordVisualTransformation(),
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword),
                            singleLine = true,
                            modifier = Modifier.weight(1f),
                        )
                        MavieGradientButton(
                            onClick = { onSwitch(target.id, pinInput) },
                            modifier = Modifier.heightIn(min = 48.dp),
                            shape = RoundedCornerShape(14.dp),
                        ) { Text("Aç", color = Color.White) }
                    }
                }
                error?.let { Text(it, color = MaterialTheme.colorScheme.error, fontSize = 12.sp) }
                HorizontalDivider(color = Color.White.copy(alpha = .12f))
                Text("Yeni Profil Ekle", color = Color.White, fontSize = 14.sp, fontWeight = FontWeight.SemiBold)
                OutlinedTextField(value = newName, onValueChange = { newName = it }, label = { Text("Profil adı") }, singleLine = true, modifier = Modifier.fillMaxWidth())
                OutlinedTextField(
                    value = newPin,
                    onValueChange = { newPin = it.filter(Char::isDigit).take(8) },
                    label = { Text("PIN (isteğe bağlı, 4-8 rakam)") },
                    visualTransformation = PasswordVisualTransformation(),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.NumberPassword),
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .heightIn(min = 48.dp)
                        .clip(RoundedCornerShape(10.dp))
                        .toggleable(value = newIsKids, role = Role.Checkbox, onValueChange = { newIsKids = it })
                        .padding(horizontal = 4.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    Checkbox(checked = newIsKids, onCheckedChange = null)
                    Text("Çocuk Profili (+18/korku gizlenir)", color = Color.White, fontSize = 12.sp)
                }
                Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                    ProfileColorPalette.take(5).forEach { (hex, colorName) ->
                        val c = runCatching { Color(android.graphics.Color.parseColor(hex)) }.getOrDefault(MavieCoral)
                        val selected = selectedColor == hex
                        Box(
                            modifier = Modifier
                                .size(48.dp)
                                .clip(CircleShape)
                                .selectable(selected = selected, role = Role.RadioButton, onClick = { selectedColor = hex })
                                .semantics { contentDescription = "Profil rengi: $colorName" },
                            contentAlignment = Alignment.Center,
                        ) {
                            Box(
                                modifier = Modifier.size(30.dp).clip(CircleShape).background(c)
                                    .border(2.dp, if (selected) Color.White else Color.Transparent, CircleShape),
                                contentAlignment = Alignment.Center,
                            ) {
                                if (selected) Icon(Icons.Rounded.Check, null, tint = Color.White, modifier = Modifier.size(16.dp))
                            }
                        }
                    }
                }
                MavieGradientButton(
                    onClick = { if (newName.isNotBlank()) onCreate(newName.trim(), selectedColor, newIsKids, newPin) },
                    enabled = newName.isNotBlank(),
                    modifier = Modifier.fillMaxWidth().heightIn(min = 48.dp),
                    shape = RoundedCornerShape(14.dp),
                ) { Text("Profil Oluştur", color = Color.White) }
            }
        },
        confirmButton = {
            TextButton(onClick = onDismiss, modifier = Modifier.heightIn(min = 48.dp)) { Text("Kapat", color = Color.White) }
        },
    )
}
