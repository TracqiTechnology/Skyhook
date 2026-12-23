; Every name a declaration brings into scope (@var), with its type (@type): a composite
; literal (`Vehicle{}`, `&Vehicle{}`) is one too.
(parameter_declaration name: (identifier) @var type: (_) @type)
(var_spec name: (identifier) @var)
(var_spec name: (identifier) @var type: (_) @type)
(short_var_declaration left: (expression_list . (identifier) @var) right: (expression_list . (composite_literal type: (type_identifier) @type)))
(short_var_declaration left: (expression_list . (identifier) @var) right: (expression_list . (unary_expression operand: (composite_literal type: (type_identifier) @type))))
(short_var_declaration left: (expression_list (identifier) @var))
; Names that hide one further out.
(range_clause left: (expression_list (identifier) @var))
(type_switch_statement alias: (expression_list (identifier) @var))
