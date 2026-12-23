(function_declaration name: (identifier) @name) @definition.function
(class_declaration name: (identifier) @name) @definition.class
(method_definition name: (property_identifier) @name) @definition.method
(lexical_declaration (variable_declarator name: (identifier) @name value: [(arrow_function) (function_expression)])) @definition.function
(variable_declaration (variable_declarator name: (identifier) @name value: [(arrow_function) (function_expression)])) @definition.function
(lexical_declaration (variable_declarator name: (identifier) @name value: (call_expression arguments: (arguments [(arrow_function) (function_expression)])))) @definition.function
; `const Ledger = class extends Base {}`: the class is the variable's
(lexical_declaration (variable_declarator name: (identifier) @name value: (class) @definition.class))
(variable_declaration (variable_declarator name: (identifier) @name value: (class) @definition.class))
