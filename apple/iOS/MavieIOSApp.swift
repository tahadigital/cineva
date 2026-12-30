import AVFoundation
import SwiftUI
import UIKit

public enum MavieTab: String, CaseIterable, Identifiable {
    case home
    case sports
    case library
    case search
    case settings

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .home: return "Ana Sayfa"
        case .sports: return "Spor"
        case .library: return "Kütüphane"
        case .search: return "Ara"
        case .settings: return "Ayarlar"
        }
    }

    public var systemImage: String {
        switch self {
        case .home: return "house.fill"
        case .sports: return "sportscourt.fill"
        case .library: return "square.grid.2x2.fill"
        case .search: return "magnifyingglass"
        case .settings: return "gearshape.fill"
        }
    }
}

public struct PlayRequest: Identifiable, Hashable {
    public var id: String { item.id }
    public var item: MediaItem
    public var detail: MediaDetail?

    public init(item: MediaItem, detail: MediaDetail? = nil) {
        self.item = item
        self.detail = detail
    }
}

@main
struct MavieIOSApp: App {
    @StateObject private var store = LibraryStore()
    @State private var showLaunch = true
    @State private var showProfileGate = true
    @State private var selectedTab: MavieTab = .home
    @State private var activePlayRequest: PlayRequest?

    init() {
        configureAudioSession()
    }

    var body: some Scene {
        WindowGroup {
            ZStack {
                MavieRootShell(
                    store: store,
                    selectedTab: $selectedTab,
                    onPlay: { item, detail in
                        activePlayRequest = PlayRequest(item: item, detail: detail)
                    }
                )
                .preferredColorScheme(.dark)

                if !showLaunch && showProfileGate {
                    MavieProfileGateView(store: store) {
                        withAnimation(.easeOut(duration: 0.28)) {
                            showProfileGate = false
                        }
                    }
                    .transition(.opacity)
                    .zIndex(9)
                }

                if showLaunch {
                    MavieLaunchView {
                        withAnimation(.easeOut(duration: 0.35)) {
                            showLaunch = false
                        }
                    }
                    .transition(.opacity)
                    .zIndex(10)
                }
            }
            .fullScreenCover(item: $activePlayRequest) { req in
                PlayerView(
                    store: store,
                    initialItem: req.item,
                    detail: req.detail,
                    onClose: { activePlayRequest = nil }
                )
            }
        }
    }

    private func configureAudioSession() {
        let session = AVAudioSession.sharedInstance()
        try? session.setCategory(.playback, mode: .moviePlayback, options: [.allowAirPlay])
        try? session.setActive(true)
    }
}

private struct MavieRootShell: View {
    @ObservedObject var store: LibraryStore
    @Binding var selectedTab: MavieTab
    var onPlay: (MediaItem, MediaDetail?) -> Void

    @Environment(\.horizontalSizeClass) private var horizontalSizeClass

    var body: some View {
        Group {
            if horizontalSizeClass == .regular {
                NavigationSplitView {
                    List(MavieTab.allCases, selection: Binding<MavieTab?>(
                        get: { selectedTab },
                        set: { if let val = $0 { selectedTab = val } }
                    )) { tab in
                        Label(tab.title, systemImage: tab.systemImage)
                            .font(.body.weight(.medium))
                            .frame(minHeight: 44)
                            .tag(tab)
                            .accessibilityLabel(tab.title)
                    }
                    .scrollContentBackground(.hidden)
                    .background(MavieTheme.cinemaBackdrop)
                    .navigationTitle("Mavie")
                } detail: {
                    tabContent(for: selectedTab)
                }
                .tint(MavieTheme.turquoise)
            } else {
                TabView(selection: $selectedTab) {
                    ForEach(MavieTab.allCases) { tab in
                        tabContent(for: tab)
                            .tabItem {
                                Label(tab.title, systemImage: tab.systemImage)
                            }
                            .tag(tab)
                    }
                }
                .toolbarBackground(.ultraThinMaterial, for: .tabBar)
                .tint(MavieTheme.turquoise)
            }
        }
        .background(MavieTheme.cinemaBackdrop.ignoresSafeArea())
    }

    @ViewBuilder
    private func tabContent(for tab: MavieTab) -> some View {
        switch tab {
        case .home:
            HomeView(store: store, onPlay: onPlay, onOpenTab: { selectedTab = $0 })
        case .sports:
            SportsView(store: store, onPlay: onPlay)
        case .library:
            LibraryView(store: store, onPlay: onPlay)
        case .search:
            SearchView(store: store, onPlay: onPlay)
        case .settings:
            SettingsView(store: store)
        }
    }
}

private struct IntroVideoLayerView: UIViewRepresentable {
    let player: AVPlayer

    func makeUIView(context: Context) -> PlayerHostView {
        let view = PlayerHostView()
        view.backgroundColor = UIColor(red: 6.0 / 255.0, green: 8.0 / 255.0, blue: 17.0 / 255.0, alpha: 1.0)
        view.playerLayer.player = player
        view.playerLayer.videoGravity = .resizeAspect
        return view
    }

    func updateUIView(_ uiView: PlayerHostView, context: Context) {
        uiView.playerLayer.player = player
    }

    final class PlayerHostView: UIView {
        override class var layerClass: AnyClass { AVPlayerLayer.self }
        var playerLayer: AVPlayerLayer { layer as! AVPlayerLayer }
    }
}

private struct MavieLaunchView: View {
    var onFinished: () -> Void

    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var scale: CGFloat = 0.88
    @State private var opacity: Double = 0.0
    @State private var player: AVPlayer? = nil
    @State private var finished = false

    private func completeOnce() {
        guard !finished else { return }
        finished = true
        player?.pause()
        onFinished()
    }

    var body: some View {
        ZStack(alignment: .bottomTrailing) {
            Color(red: 6.0 / 255.0, green: 8.0 / 255.0, blue: 17.0 / 255.0)
                .ignoresSafeArea()

            if let player, !reduceMotion {
                IntroVideoLayerView(player: player)
                    .ignoresSafeArea()
                    .onReceive(NotificationCenter.default.publisher(for: .AVPlayerItemDidPlayToEndTime, object: player.currentItem)) { _ in
                        completeOnce()
                    }
                Button("Atla ›") {
                    completeOnce()
                }
                .font(.caption.weight(.semibold))
                .foregroundStyle(.white.opacity(0.75))
                .padding(.horizontal, 14)
                .padding(.vertical, 8)
                .background(.ultraThinMaterial, in: Capsule())
                .padding(24)
            } else {
                VStack(spacing: 18) {
                    MavieLogoMark(size: 96, animateSweep: true)
                        .scaleEffect(scale)
                        .opacity(opacity)

                    VStack(spacing: 6) {
                        Text("Mavie")
                            .font(.system(size: 36, weight: .bold, design: .rounded))
                            .foregroundStyle(.white)
                        Text("Kişisel Medya & IPTV Merkezi")
                            .font(.subheadline)
                            .foregroundStyle(MavieTheme.muted)
                    }
                    .opacity(opacity)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .contentShape(Rectangle())
        .onTapGesture { completeOnce() }
        .onAppear {
            if !reduceMotion, let url = Bundle.main.url(forResource: "mavie-intro", withExtension: "mp4") {
                let p = AVPlayer(url: url)
                p.volume = 0.7
                self.player = p
                p.play()
                Task { @MainActor in
                    try? await Task.sleep(nanoseconds: 4_000_000_000)
                    completeOnce()
                }
            } else {
                if reduceMotion {
                    scale = 1.0
                    opacity = 1.0
                } else {
                    withAnimation(.spring(response: 0.55, dampingFraction: 0.78)) {
                        scale = 1.0
                        opacity = 1.0
                    }
                }
                Task { @MainActor in
                    try? await Task.sleep(nanoseconds: reduceMotion ? 350_000_000 : 1_050_000_000)
                    completeOnce()
                }
            }
        }
    }
}

private func profileSwatchColor(_ hex: String) -> Color {
    let cleaned = hex.trimmingCharacters(in: CharacterSet.alphanumerics.inverted)
    guard cleaned.count == 6, let rgb = UInt64(cleaned, radix: 16) else { return MavieTheme.purple }
    let r = Double((rgb >> 16) & 0xFF) / 255.0
    let g = Double((rgb >> 8) & 0xFF) / 255.0
    let b = Double(rgb & 0xFF) / 255.0
    return Color(red: r, green: g, blue: b)
}

private struct MavieProfileGateView: View {
    @ObservedObject var store: LibraryStore
    var onEntered: () -> Void

    @State private var manageMode = false
    @State private var pinTarget: UserProfile? = nil
    @State private var pinInput = ""
    @State private var errorMessage: String? = nil
    @State private var showCreateSheet = false
    @State private var editTarget: UserProfile? = nil

    private let palette = ["#7C3AED", "#06B6D4", "#34C759", "#5E5CE6", "#0A84FF", "#E11D48", "#F59E0B"]

    var body: some View {
        ZStack {
            MavieTheme.cinemaBackdrop.ignoresSafeArea()
            ScrollView {
                VStack(spacing: 22) {
                    Spacer(minLength: 24)
                    HStack(spacing: 10) {
                        MavieLogoMark(size: 36, animateSweep: false)
                        Text("mavie.")
                            .font(.system(size: 26, weight: .heavy, design: .rounded))
                            .foregroundStyle(.white)
                    }
                    Text(manageMode ? "Profilleri Yönet" : "Kim izliyor?")
                        .font(.system(size: 32, weight: .bold, design: .rounded))
                        .foregroundStyle(.white)
                    Text(manageMode ? "Şifre (PIN) veya yaş sınırlaması düzenlemek için bir profil seçin." : "İzleme geçmişi, favoriler ve yaş sınırlamaları profilinize özel saklanır.")
                        .font(.subheadline)
                        .foregroundStyle(MavieTheme.muted)
                        .multilineTextAlignment(.center)
                        .padding(.horizontal, 24)

                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 112, maximum: 148), spacing: 18)], spacing: 18) {
                        ForEach(store.profiles) { profile in
                            Button {
                                errorMessage = nil
                                if manageMode {
                                    editTarget = profile
                                } else if profile.hasPin {
                                    pinTarget = profile
                                    pinInput = ""
                                } else {
                                    try? store.switchProfile(id: profile.id)
                                    onEntered()
                                }
                            } label: {
                                VStack(spacing: 10) {
                                    ZStack {
                                        RoundedRectangle(cornerRadius: 22, style: .continuous)
                                            .fill(profileSwatchColor(profile.avatarColor))
                                            .frame(width: 92, height: 92)
                                        Text(String(profile.name.prefix(1)).uppercased())
                                            .font(.system(size: 38, weight: .heavy, design: .rounded))
                                            .foregroundStyle(.white)
                                        if manageMode {
                                            RoundedRectangle(cornerRadius: 22, style: .continuous)
                                                .fill(Color.black.opacity(0.5))
                                                .frame(width: 92, height: 92)
                                            Image(systemName: "pencil")
                                                .font(.title2.bold())
                                                .foregroundStyle(.white)
                                        }
                                    }
                                    Text(profile.name)
                                        .font(.subheadline.weight(.semibold))
                                        .foregroundStyle(.white)
                                        .lineLimit(1)
                                    HStack(spacing: 6) {
                                        Text(profile.ageLimit <= 7 ? "7+ Çocuk" : "\(profile.ageLimit)+")
                                            .font(.caption2.bold())
                                            .padding(.horizontal, 8)
                                            .padding(.vertical, 2)
                                            .background(Color.white.opacity(0.12), in: Capsule())
                                            .foregroundStyle(profile.ageLimit <= 7 ? Color.mint : Color.white.opacity(0.85))
                                        if profile.hasPin {
                                            Image(systemName: "lock.fill")
                                                .font(.caption2)
                                                .foregroundStyle(MavieTheme.cyanDot)
                                        }
                                    }
                                }
                            }
                            .buttonStyle(.plain)
                        }
                        Button {
                            showCreateSheet = true
                        } label: {
                            VStack(spacing: 10) {
                                RoundedRectangle(cornerRadius: 22, style: .continuous)
                                    .strokeBorder(Color.white.opacity(0.28), style: StrokeStyle(lineWidth: 2, dash: [6]))
                                    .frame(width: 92, height: 92)
                                    .overlay(Image(systemName: "plus").font(.title).foregroundStyle(.white))
                                Text("Profil Ekle")
                                    .font(.subheadline.weight(.semibold))
                                    .foregroundStyle(.white)
                            }
                        }
                        .buttonStyle(.plain)
                    }
                    .padding(.horizontal, 24)

                    if let err = errorMessage {
                        Text(err).font(.footnote).foregroundStyle(MavieTheme.danger)
                    }

                    Button(manageMode ? "Bitti" : "Profilleri Yönet") {
                        manageMode.toggle()
                    }
                    .buttonStyle(MavieGhostButtonStyle(compact: true))
                    Spacer(minLength: 24)
                }
            }
        }
        .alert("PIN Doğrulaması", isPresented: Binding(get: { pinTarget != nil }, set: { if !$0 { pinTarget = nil } })) {
            SecureField("4-8 haneli PIN", text: $pinInput)
                .keyboardType(.numberPad)
            Button("Giriş Yap") {
                guard let target = pinTarget else { return }
                do {
                    try store.switchProfile(id: target.id, pinAttempt: pinInput)
                    pinTarget = nil
                    onEntered()
                } catch {
                    errorMessage = error.localizedDescription
                }
            }
            Button("Vazgeç", role: .cancel) { pinTarget = nil }
        } message: {
            Text("\(pinTarget?.name ?? "Profil") için PIN kodunu girin.")
        }
        .sheet(isPresented: $showCreateSheet) {
            IOSProfileEditorSheet(store: store, existing: nil, palette: palette)
        }
        .sheet(item: $editTarget) { target in
            IOSProfileEditorSheet(store: store, existing: target, palette: palette)
        }
    }
}

private struct IOSProfileEditorSheet: View {
    @ObservedObject var store: LibraryStore
    var existing: UserProfile?
    var palette: [String]
    @Environment(\.dismiss) private var dismiss

    @State private var name = ""
    @State private var selectedAge = 18
    @State private var selectedColor = "#7C3AED"
    @State private var currentPin = ""
    @State private var newPin = ""
    @State private var clearPin = false
    @State private var error: String? = nil

    var body: some View {
        NavigationStack {
            Form {
                Section("Profil Bilgisi") {
                    TextField("Profil adı", text: $name)
                    Picker("Yaş Sınırlaması", selection: $selectedAge) {
                        Text("Genel (18+)").tag(18)
                        Text("16+").tag(16)
                        Text("13+").tag(13)
                        Text("Çocuk (7+)").tag(7)
                    }
                    Picker("Renk", selection: $selectedColor) {
                        ForEach(palette, id: \.self) { hex in
                            Text(hex).tag(hex)
                        }
                    }
                }
                Section("PIN Koruması") {
                    if existing?.hasPin == true {
                        SecureField("Mevcut PIN (gerekli)", text: $currentPin).keyboardType(.numberPad)
                        Toggle("PIN kilidini kaldır", isOn: $clearPin)
                    }
                    if !clearPin {
                        SecureField(existing?.hasPin == true ? "Yeni PIN (boş = değişmez)" : "PIN (isteğe bağlı, 4-8 rakam)", text: $newPin)
                            .keyboardType(.numberPad)
                    }
                }
                if let err = error {
                    Section { Text(err).foregroundStyle(.red) }
                }
                if let existing, existing.id != "default" {
                    Section {
                        Button("Profili Sil", role: .destructive) {
                            try? store.removeProfile(id: existing.id)
                            dismiss()
                        }
                    }
                }
            }
            .navigationTitle(existing == nil ? "Yeni Profil" : "Profili Düzenle")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Vazgeç") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Kaydet") {
                        do {
                            if let existing {
                                try store.updateProfile(
                                    id: existing.id,
                                    name: name,
                                    avatarColor: selectedColor,
                                    isKids: selectedAge <= 7,
                                    ageLimit: selectedAge,
                                    currentPin: currentPin,
                                    newPin: newPin,
                                    clearPin: clearPin
                                )
                            } else {
                                try store.addProfile(
                                    name: name,
                                    avatarColor: selectedColor,
                                    isKids: selectedAge <= 7,
                                    ageLimit: selectedAge,
                                    pin: newPin
                                )
                            }
                            dismiss()
                        } catch {
                            self.error = error.localizedDescription
                        }
                    }
                    .disabled(name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
            .onAppear {
                if let existing {
                    name = existing.name
                    selectedAge = existing.ageLimit
                    selectedColor = existing.avatarColor
                }
            }
        }
    }
}

public struct MavieEmptyStateCard: View {
    public var systemImage: String
    public var title: String
    public var message: String
    public var actionTitle: String?
    public var action: (() -> Void)?

    public init(
        systemImage: String,
        title: String,
        message: String,
        actionTitle: String? = nil,
        action: (() -> Void)? = nil
    ) {
        self.systemImage = systemImage
        self.title = title
        self.message = message
        self.actionTitle = actionTitle
        self.action = action
    }

    public var body: some View {
        VStack(spacing: 14) {
            Image(systemName: systemImage)
                .font(.system(size: 36, weight: .semibold))
                .foregroundStyle(MavieTheme.amber)
            Text(title)
                .font(.headline)
                .foregroundStyle(.white)
            Text(message)
                .font(.subheadline)
                .foregroundStyle(MavieTheme.muted)
                .multilineTextAlignment(.center)
            if let actionTitle, let action {
                Button(action: action) {
                    Text(actionTitle)
                }
                .buttonStyle(MaviePrimaryButtonStyle(compact: true))
                .accessibilityLabel(actionTitle)
            }
        }
        .padding(24)
        .frame(maxWidth: .infinity)
        .mavieCard()
    }
}

public struct MediaPosterCard: View {
    public var item: MediaItem
    public var progress: WatchProgress?
    public var isFavorite: Bool
    public var onToggleFavorite: () -> Void

    public init(
        item: MediaItem,
        progress: WatchProgress?,
        isFavorite: Bool,
        onToggleFavorite: @escaping () -> Void
    ) {
        self.item = item
        self.progress = progress
        self.isFavorite = isFavorite
        self.onToggleFavorite = onToggleFavorite
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            ZStack(alignment: .topTrailing) {
                posterArtwork
                    .frame(height: 200)
                    .frame(maxWidth: .infinity)
                    .clipped()
                    .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                    .accessibilityHidden(true)

                Button(action: onToggleFavorite) {
                    Image(systemName: isFavorite ? "heart.fill" : "heart")
                        .font(.subheadline.weight(.bold))
                        .foregroundStyle(isFavorite ? MavieTheme.cyanDot : .white)
                        .frame(width: 44, height: 44)
                        .background(
                            Circle()
                                .fill(.ultraThinMaterial)
                                .overlay(Circle().fill(MavieTheme.glassTint))
                                .overlay(Circle().strokeBorder(MavieTheme.specularBorder, lineWidth: 1))
                        )
                }
                .padding(6)
                .accessibilityLabel(isFavorite ? "\(item.name) favorilerden çıkar" : "\(item.name) favorilere ekle")
            }

            if let progress, progress.durationSeconds > 0 {
                ProgressView(value: progress.progressFraction)
                    .tint(MavieTheme.coral)
            }

            Text(item.name)
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(.white)
                .lineLimit(2)

            HStack(spacing: 6) {
                if !item.categoryName.isEmpty {
                    Text(item.categoryName)
                        .lineLimit(1)
                } else {
                    Text(item.kind.displayTitle)
                }
                if item.rating > 0 {
                    Spacer(minLength: 4)
                    Label(String(format: "%.1f", item.rating), systemImage: "star.fill")
                        .foregroundStyle(MavieTheme.amber)
                }
            }
            .font(.caption)
            .foregroundStyle(MavieTheme.muted)
        }
        .padding(10)
        .mavieCard(cornerRadius: 16)
        .accessibilityElement(children: .contain)
    }

    @ViewBuilder
    private var posterArtwork: some View {
        if let url = URL(string: item.poster), !item.poster.isEmpty {
            AsyncImage(url: url) { phase in
                switch phase {
                case .success(let image):
                    image.resizable().scaledToFill()
                default:
                    fallbackArtwork
                }
            }
        } else {
            fallbackArtwork
        }
    }

    private var fallbackArtwork: some View {
        ZStack {
            LinearGradient(
                colors: [MavieTheme.panelElevated, MavieTheme.bgDeep],
                startPoint: .topLeading,
                endPoint: .bottomTrailing
            )
            Image(systemName: item.kind == .live ? "dot.radiowaves.left.and.right" : "film.stack")
                .font(.system(size: 32))
                .foregroundStyle(MavieTheme.amber.opacity(0.85))
        }
    }
}
