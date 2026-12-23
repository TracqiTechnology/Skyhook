; Every name a declaration brings into scope (@var), with its annotated type (@type) or the
; class it is built from (@ctor). A class's attributes are read through `self.`.
(parameters (identifier) @var)
(typed_parameter (identifier) @var type: (type) @type)
(typed_default_parameter name: (identifier) @var type: (type) @type)
(default_parameter name: (identifier) @var)
(assignment left: (identifier) @var)
(assignment left: (identifier) @var type: (type) @type)
(assignment left: (identifier) @var right: (call function: (identifier) @ctor))
; Names that hide one further out.
(lambda_parameters (identifier) @var)
(for_statement left: (identifier) @var)
(for_in_clause left: (identifier) @var)
(as_pattern_target (identifier) @var)
(list_splat_pattern (identifier) @var)
(dictionary_splat_pattern (identifier) @var)
