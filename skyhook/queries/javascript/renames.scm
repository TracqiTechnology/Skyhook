;; Modules and classes that a file calls by another name (@as).
(import_statement (import_clause (namespace_import (identifier) @as)) source: (string (string_fragment) @name))
(import_specifier name: (identifier) @name alias: (identifier) @as)
