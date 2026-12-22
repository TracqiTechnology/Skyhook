; Every name a declaration brings into scope (@var), with its type when the
; declaration gives one (@type), or the class it is built from (@ctor). A name
; with no type still hides one of the same name further out.
(class_parameter (identifier) @var)
(class_parameter (identifier) @var . [(user_type) (nullable_type)] @type)
(parameter (identifier) @var)
(parameter (identifier) @var . [(user_type) (nullable_type)] @type)
(variable_declaration (identifier) @var)
(variable_declaration (identifier) @var . [(user_type) (nullable_type)] @type)
(catch_block (identifier) @var . [(user_type) (nullable_type)] @type)
(setter (identifier) @var)
; `val gson = Gson()`
(property_declaration (variable_declaration (identifier) @var) . (call_expression . (identifier) @ctor))
; `val v = x as Vehicle`, `val v = x as? Vehicle ?: return`
(property_declaration (variable_declaration (identifier) @var) . (as_expression [(user_type) (nullable_type)] @type .))
(property_declaration (variable_declaration (identifier) @var) . (binary_expression . (as_expression [(user_type) (nullable_type)] @type .)))
