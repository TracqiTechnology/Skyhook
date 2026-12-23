; `class A extends ns.Base implements Provider`, `interface Store extends Base<T>`.
(class_declaration name: (type_identifier) @name (class_heritage (extends_clause value: [(identifier) (member_expression)] @super)))
(class_declaration name: (type_identifier) @name (class_heritage (implements_clause (_) @super)))
(abstract_class_declaration name: (type_identifier) @name (class_heritage (extends_clause value: [(identifier) (member_expression)] @super)))
(abstract_class_declaration name: (type_identifier) @name (class_heritage (implements_clause (_) @super)))
(interface_declaration name: (type_identifier) @name (extends_type_clause (_) @super))
; `const Ledger = class extends Base implements Store {}`
(variable_declarator name: (identifier) @name value: (class (class_heritage (extends_clause value: [(identifier) (member_expression)] @super))))
(variable_declarator name: (identifier) @name value: (class (class_heritage (implements_clause (_) @super))))
