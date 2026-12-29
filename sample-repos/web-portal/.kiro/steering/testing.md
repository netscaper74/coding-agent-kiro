---
inclusion: fileMatch
fileMatchPattern: "**/{test_*.py,*_test.py,*_test.go,*.test.ts,*.test.tsx,*.spec.ts,*Test.java,tests/**,__tests__/**}"
---
# Writing tests here

- Call `find_tests` for the code under test and follow the existing test layout, naming and
  fixtures. Call `standards_for` with `topics: ["testing"]`.
- Every changed public function gets tests for the happy path, boundary values and at least
  one failure case.
- Name tests by behaviour: `test_<unit>_<condition>_<expected>` (or the language's
  equivalent). Use arrange / act / assert. No shared mutable fixtures.
- Money values in tests use the same types as production code (Decimal, BigDecimal or
  integer minor units), never floats.
