(function_declaration name: (identifier) @name) @definition.function
(class_declaration name: (type_identifier) @name) @definition.class
(interface_declaration name: (type_identifier) @name) @definition.class
(method_definition name: (property_identifier) @name) @definition.method
(lexical_declaration (variable_declarator name: (identifier) @name value: [(arrow_function) (function_expression)])) @definition.function
(variable_declaration (variable_declarator name: (identifier) @name value: [(arrow_function) (function_expression)])) @definition.function
(lexical_declaration (variable_declarator name: (identifier) @name value: (call_expression arguments: (arguments [(arrow_function) (function_expression)])))) @definition.function
(type_alias_declaration name: (type_identifier) @name) @definition.type
(enum_declaration name: (identifier) @name) @definition.enum
(program (lexical_declaration (variable_declarator name: (identifier) @name value: [(call_expression) (satisfies_expression (call_expression)) (as_expression (call_expression))])) @definition.constant)
(program (export_statement (lexical_declaration (variable_declarator name: (identifier) @name value: [(call_expression) (satisfies_expression (call_expression)) (as_expression (call_expression))])) @definition.constant))
(method_signature name: (property_identifier) @name) @definition.method
(abstract_method_signature name: (property_identifier) @name) @definition.method
(abstract_class_declaration name: (type_identifier) @name) @definition.class
; `const Ledger = class extends Base {}`: the class is the variable's
(lexical_declaration (variable_declarator name: (identifier) @name value: (class) @definition.class))
(variable_declaration (variable_declarator name: (identifier) @name value: (class) @definition.class))
