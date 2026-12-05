# Good and Bad Tests

## Good tests

A good test describes observable behavior through a public interface, survives internal refactoring, and uses an independent expected result.

```go
func TestNormalizeFundingIntervalTo24h(t *testing.T) {
    got := NormalizeFundingRate(0.0002, 1*time.Hour)
    if got != 0.0048 {
        t.Fatalf("NormalizeFundingRate() = %v, want %v", got, 0.0048)
    }
}
```

Use examples grounded in a specification or independently verified calculation. For financial arithmetic, include units, precision assumptions, and rounding behavior.

## Bad tests

Avoid tests that:
- assert private helper calls or internal call order instead of behavior;
- calculate expected values by repeating the implementation algorithm;
- query internal storage or side channels when a public read interface exists;
- use snapshots or fixtures that merely mirror the implementation under test;
- become red on unrelated failures rather than the reported behavior.

One logical behavior per test is a useful default; split only when doing so improves diagnosis and clarity.
