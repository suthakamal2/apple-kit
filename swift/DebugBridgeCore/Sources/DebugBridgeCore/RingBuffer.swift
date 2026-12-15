/// A fixed-capacity FIFO ring buffer. Pure value type — no heap indirection,
/// no locking. Callers that share a buffer across concurrency boundaries (e.g.
/// inside an actor) are responsible for serialisation.
///
/// When the buffer is full, `append(_:)` silently drops the oldest element
/// before inserting the new one, keeping the newest `capacity` entries.
public struct RingBuffer<Element> {
    private var storage: [Element?]
    private var head: Int    // index of the oldest element (next read position)
    private var tail: Int    // index of the next write position
    private var _count: Int

    /// The maximum number of elements this buffer holds.
    public let capacity: Int

    /// Create a ring buffer with the given fixed capacity.
    ///
    /// - Precondition: `capacity > 0`
    public init(capacity: Int) {
        precondition(capacity > 0, "RingBuffer capacity must be positive")
        self.capacity = capacity
        self.storage = Array(repeating: nil, count: capacity)
        self.head = 0
        self.tail = 0
        self._count = 0
    }

    /// The number of elements currently held.
    public var count: Int { _count }

    /// True when the buffer holds no elements.
    public var isEmpty: Bool { _count == 0 }

    /// Append an element. If the buffer is full the oldest element is dropped.
    public mutating func append(_ element: Element) {
        if _count == capacity {
            // Drop oldest: advance head past it.
            head = (head + 1) % capacity
            _count -= 1
        }
        storage[tail] = element
        tail = (tail + 1) % capacity
        _count += 1
    }

    /// Return all elements in oldest-to-newest order without removing them.
    public func snapshot() -> [Element] {
        guard _count > 0 else { return [] }
        var result: [Element] = []
        result.reserveCapacity(_count)
        for i in 0 ..< _count {
            let idx = (head + i) % capacity
            if let element = storage[idx] {
                result.append(element)
            }
        }
        return result
    }

    /// Remove all elements.
    public mutating func clear() {
        storage = Array(repeating: nil, count: capacity)
        head = 0
        tail = 0
        _count = 0
    }
}
