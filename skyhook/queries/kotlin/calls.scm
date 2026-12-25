(call_expression (identifier) @name) @reference.call

(call_expression
  (unary_expression
    (identifier) @name .)) @reference.call

(call_expression
  (navigation_expression
    (_) @qualifier
    .
    (identifier) @name .)) @reference.call

(callable_reference (identifier) @name .) @reference.call
(navigation_expression (_) @qualifier "::" (identifier) @name .) @reference.call

; `make<Repo>(x)` and `make<Repo> { }` read as two comparisons, `(make < Repo) > (x)`, when
; there is one type argument. Kotlin has no such pair of comparisons: it is a call.
(binary_expression
  left: (binary_expression left: [
    (identifier) @name
    (navigation_expression (_) @qualifier . (identifier) @name .)
    (unary_expression (identifier) @name .)
    (binary_expression [(identifier) @name (navigation_expression (_) @qualifier . (identifier) @name .)] .)
    (in_expression [(identifier) @name (navigation_expression (_) @qualifier . (identifier) @name .)] .)
    (infix_expression [(identifier) @name (navigation_expression (_) @qualifier . (identifier) @name .)] .)
    (range_expression [(identifier) @name (navigation_expression (_) @qualifier . (identifier) @name .)] .)] "<")
  ">") @reference.call

; `a + make<Repo, Page>(x)`, read as `(a + make)<Repo, Page>(x)`
(call_expression
  [(binary_expression [(identifier) @name (navigation_expression (_) @qualifier . (identifier) @name .)] .)
   (in_expression [(identifier) @name (navigation_expression (_) @qualifier . (identifier) @name .)] .)
   (infix_expression [(identifier) @name (navigation_expression (_) @qualifier . (identifier) @name .)] .)
   (range_expression [(identifier) @name (navigation_expression (_) @qualifier . (identifier) @name .)] .)]
  (type_arguments)) @reference.call
