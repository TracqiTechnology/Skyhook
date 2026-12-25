(user_type (identifier) @name)
(navigation_expression . (identifier) @name)
; The type argument of `make<Repo> { }`, read as `(make < Repo) > { }` (see calls.scm).
(binary_expression left: (binary_expression "<" right: [(identifier) @name (navigation_expression (identifier) @name .)]) ">")
