import SwiftUI

struct GuestTouch {
    enum Phase { case down, move, up }
    let phase: Phase
    let x: CGFloat
    let y: CGFloat
}

@MainActor
final class GuestTouchQueue {
    private var pending: [GuestTouch] = []
    let updates: AsyncStream<Void>
    private let wake: AsyncStream<Void>.Continuation

    init() {
        (updates, wake) = AsyncStream.makeStream(bufferingPolicy: .bufferingNewest(1))
    }

    func enqueue(_ event: GuestTouch) {
        if event.phase == .move, pending.last?.phase == .move {
            pending[pending.count - 1] = event
        } else {
            pending.append(event)
        }
        wake.yield(())
    }

    func pop() -> GuestTouch? {
        pending.isEmpty ? nil : pending.removeFirst()
    }

    func finish() {
        wake.finish()
    }
}

struct GuestDisplay: View {
    let control: RuntimeControl?
    @State private var touchEvents: GuestTouchQueue?
    @State private var image: CGImage?
    @State private var touchDown = false

    var body: some View {
        ZStack {
            Color.black
            if let image {
                GeometryReader { geometry in
                    let scale = min(geometry.size.width / CGFloat(image.width),
                                    geometry.size.height / CGFloat(image.height))
                    let width = CGFloat(image.width) * scale
                    let height = CGFloat(image.height) * scale
                    let panel = Image(decorative: image, scale: 1)
                        .resizable()
                        .interpolation(.medium)
                        .frame(width: width, height: height)
                        .accessibilityLabel("Guest display")
                    Group {
                        if let touchEvents, width > 0, height > 0 {
                            panel.gesture(DragGesture(minimumDistance: 0)
                                .onChanged { value in
                                    touchEvents.enqueue(event(touchDown ? .move : .down, at: value.location, width: width, height: height))
                                    touchDown = true
                                }
                                .onEnded { value in
                                    touchEvents.enqueue(event(.up, at: value.location, width: width, height: height))
                                    touchDown = false
                                })
                        } else {
                            panel
                        }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            } else {
                Text("Waiting for guest display").foregroundStyle(.white.opacity(0.7)).font(.callout)
                    .multilineTextAlignment(.center).padding()
            }
        }
        .clipped()
        .task(id: control?.files.qmp) {
            touchDown = false
            guard let control else { return }
            let queue = GuestTouchQueue()
            touchEvents = queue
            defer {
                queue.finish()
                if touchEvents === queue { touchEvents = nil }
            }
            var activeTouch: GuestTouch?
            for await _ in queue.updates {
                while !Task.isCancelled, let event = queue.pop() {
                    if (try? await control.sendTouch(event)) != nil {
                        activeTouch = event.phase == .up ? nil : event
                    }
                }
            }
            if let activeTouch {
                try? await control.sendTouch(GuestTouch(phase: .up, x: activeTouch.x, y: activeTouch.y))
            }
        }
        .task(id: control?.files.qmp) {
            image = nil
            guard let control else { return }
            while !Task.isCancelled {
                do {
                    if control.files.streamsDisplay {
                        for try await frame in DisplayStream.frames(at: control.files.display) {
                            try Task.checkCancellation()
                            image = frame
                        }
                    } else {
                        let frame = try await control.frame()
                        try Task.checkCancellation()
                        image = frame
                        try await Task.sleep(for: .milliseconds(100))
                    }
                } catch {
                    try? await Task.sleep(for: .milliseconds(350))
                }
            }
        }
    }

    private func event(_ phase: GuestTouch.Phase, at point: CGPoint, width: CGFloat, height: CGFloat) -> GuestTouch {
        GuestTouch(phase: phase, x: min(1, max(0, point.x / width)), y: min(1, max(0, point.y / height)))
    }
}
