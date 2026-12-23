; Every name a declaration brings into scope (@var), with its type when the declaration
; gives one (@type), or the type it is built from (@ctor): what a field read on it reads.
(property_declaration name: (pattern bound_identifier: (simple_identifier) @var))
(property_declaration name: (pattern bound_identifier: (simple_identifier) @var) (type_annotation [(user_type) (optional_type)] @type))
(property_declaration name: (pattern bound_identifier: (simple_identifier) @var) (call_expression (simple_identifier) @ctor))
(parameter name: (simple_identifier) @var)
(parameter name: (simple_identifier) @var [(user_type) (optional_type)] @type)
; Names that hide one further out: closure parameters, loop and catch bindings. `if let car = car`
; and `guard let car = car` take the type of the name they unwrap (@alias).
(lambda_parameter name: (simple_identifier) @var)
(lambda_parameter name: (simple_identifier) @var [(user_type) (optional_type)] @type)
(for_statement item: (pattern bound_identifier: (simple_identifier) @var))
(catch_block error: (pattern bound_identifier: (simple_identifier) @var))
(if_statement bound_identifier: (simple_identifier) @var)
(if_statement bound_identifier: (simple_identifier) @var . (simple_identifier) @alias)
(guard_statement bound_identifier: (simple_identifier) @var)
(guard_statement bound_identifier: (simple_identifier) @var . (simple_identifier) @alias)
; `for (i, car) in xs`, `let (i, car) = t`, `case .some(let car)` and `case let .some(car)`
(for_statement item: (pattern (pattern (simple_identifier) @var)))
(property_declaration name: (pattern (pattern (simple_identifier) @var)))
(switch_pattern (pattern (pattern bound_identifier: (simple_identifier) @var)))
(switch_pattern (pattern (value_binding_pattern) (pattern (simple_identifier) @var)))
