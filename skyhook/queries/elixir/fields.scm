; A struct's fields: `defstruct [:items, total: 0]`, `defstruct name: nil`.
((call target: (identifier) @_d (arguments (list (atom) @name @definition.field))) (#eq? @_d "defstruct"))
((call target: (identifier) @_d (arguments (list (keywords (pair key: (keyword) @name) @definition.field)))) (#eq? @_d "defstruct"))
((call target: (identifier) @_d (arguments (keywords (pair key: (keyword) @name) @definition.field))) (#eq? @_d "defstruct"))
