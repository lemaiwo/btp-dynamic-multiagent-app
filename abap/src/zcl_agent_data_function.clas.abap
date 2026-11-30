"! Maps a function module interface to an OData function import and calls it.
"! Flat importing parameters become import parameters. One table parameter
"! becomes a collection result; otherwise the flat exporting parameters become
"! one complex result. A module that cannot be mapped says why.
CLASS zcl_agent_data_function DEFINITION
  PUBLIC
  FINAL
  CREATE PUBLIC.

  PUBLIC SECTION.
    TYPES:
      BEGIN OF ty_param,
        name     TYPE string,
        field    TYPE zcl_agent_data_fields=>ty_field,
        optional TYPE abap_bool,
      END OF ty_param.
    TYPES tt_params TYPE STANDARD TABLE OF ty_param WITH DEFAULT KEY.
    TYPES tt_rows TYPE STANDARD TABLE OF fupararef WITH DEFAULT KEY.
    TYPES:
      BEGIN OF ty_name_value,
        name  TYPE string,
        value TYPE string,
      END OF ty_name_value.
    TYPES tt_name_values TYPE STANDARD TABLE OF ty_name_value WITH DEFAULT KEY.
    TYPES:
      BEGIN OF ty_signature,
        funcname       TYPE rs38l_fnam,
        mappable       TYPE abap_bool,
        reason         TYPE string,
        inputs         TYPE tt_params,
        outputs        TYPE tt_params,
        table_param    TYPE string,
        line_structure TYPE string,
        exceptions     TYPE string_table,
      END OF ty_signature.

    "! The mapped interface of an active function module.
    METHODS signature
      IMPORTING iv_function         TYPE csequence
      RETURNING VALUE(rs_signature) TYPE ty_signature.

    "! The mapping rules on FUPARAREF rows.
    METHODS map_parameters
      IMPORTING iv_function         TYPE csequence
                it_rows             TYPE tt_rows
      RETURNING VALUE(rs_signature) TYPE ty_signature.

    "! Calls the module; the result is a table, or a structure of the outputs.
    "! @raising zcx_agent_data | unknown or missing parameter, module exception
    METHODS call
      IMPORTING is_signature   TYPE ty_signature
                it_parameters  TYPE tt_name_values
      RETURNING VALUE(rr_data) TYPE REF TO data
      RAISING   zcx_agent_data.

  PRIVATE SECTION.
    "! The flat description of a parameter's type; empty edm_type = not flat.
    METHODS flat_param
      IMPORTING is_row          TYPE fupararef
      RETURNING VALUE(rs_param) TYPE ty_param.

    METHODS table_line_of
      IMPORTING is_row         TYPE fupararef
      RETURNING VALUE(rv_line) TYPE string.

    METHODS bind_inputs
      IMPORTING is_signature  TYPE ty_signature
                it_parameters TYPE tt_name_values
      CHANGING  ct_bind       TYPE abap_func_parmbind_tab
      RAISING   zcx_agent_data.

    METHODS output_structure
      IMPORTING is_signature   TYPE ty_signature
                it_bind        TYPE abap_func_parmbind_tab
      RETURNING VALUE(rr_data) TYPE REF TO data.

    METHODS exception_table
      IMPORTING is_signature    TYPE ty_signature
      RETURNING VALUE(rt_table) TYPE abap_func_excpbind_tab.

ENDCLASS.


CLASS zcl_agent_data_function IMPLEMENTATION.

  METHOD signature.
    DATA lv_name TYPE rs38l_fnam.
    DATA lt_rows TYPE tt_rows.
    lv_name = to_upper( iv_function ).
    SELECT SINGLE funcname FROM tfdir WHERE funcname = @lv_name INTO @DATA(lv_found).
    IF sy-subrc <> 0.
      rs_signature = VALUE #( funcname = lv_name reason = `function module not found` ).
      RETURN.
    ENDIF.
    SELECT * FROM fupararef
      WHERE funcname = @lv_name
        AND r3state  = 'A'
      ORDER BY paramtype, pposition
      INTO TABLE @lt_rows.
    rs_signature = map_parameters( iv_function = lv_found it_rows = lt_rows ).
  ENDMETHOD.

  METHOD map_parameters.
    DATA lt_tables TYPE STANDARD TABLE OF ty_name_value WITH DEFAULT KEY.
    rs_signature-funcname = to_upper( iv_function ).
    rs_signature-mappable = abap_true.

    LOOP AT it_rows INTO DATA(ls_row).
      CASE ls_row-paramtype.
        WHEN 'I'.
          DATA(ls_input) = flat_param( ls_row ).
          IF ls_input-field-edm_type IS NOT INITIAL.
            APPEND ls_input TO rs_signature-inputs.
          ELSEIF ls_row-optional = abap_false.
            rs_signature-mappable = abap_false.
            rs_signature-reason   = |importing parameter { ls_row-parameter } is not flat|.
            RETURN.
          ENDIF.
        WHEN 'C'.
          IF ls_row-optional = abap_false.
            rs_signature-mappable = abap_false.
            rs_signature-reason   = |changing parameter { ls_row-parameter } is mandatory|.
            RETURN.
          ENDIF.
        WHEN 'E'.
          DATA(ls_output) = flat_param( ls_row ).
          IF ls_output-field-edm_type IS NOT INITIAL.
            APPEND ls_output TO rs_signature-outputs.
          ELSE.
            DATA(lv_line) = table_line_of( ls_row ).
            IF lv_line IS NOT INITIAL.
              APPEND VALUE #( name = ls_row-parameter value = lv_line ) TO lt_tables.
            ENDIF.
          ENDIF.
        WHEN 'T'.
          IF ls_row-structure IS NOT INITIAL.
            APPEND VALUE #( name = ls_row-parameter value = ls_row-structure ) TO lt_tables.
          ENDIF.
        WHEN 'X'.
          APPEND CONV string( ls_row-parameter ) TO rs_signature-exceptions.
      ENDCASE.
    ENDLOOP.

    IF lines( lt_tables ) = 1.
      rs_signature-table_param    = lt_tables[ 1 ]-name.
      rs_signature-line_structure = lt_tables[ 1 ]-value.
      CLEAR rs_signature-outputs.
    ELSEIF rs_signature-outputs IS INITIAL.
      rs_signature-mappable = abap_false.
      rs_signature-reason   = `no result: no flat exporting parameter and not exactly one table`.
    ENDIF.
  ENDMETHOD.

  METHOD call.
    DATA lt_bind TYPE abap_func_parmbind_tab.
    DATA lr_table TYPE REF TO data.

    bind_inputs( EXPORTING is_signature  = is_signature
                           it_parameters = it_parameters
                 CHANGING  ct_bind       = lt_bind ).
    TRY.
        IF is_signature-table_param IS NOT INITIAL.
          CREATE DATA lr_table TYPE STANDARD TABLE OF (is_signature-line_structure).
          INSERT VALUE #( name = is_signature-table_param kind = abap_func_tables value = lr_table )
            INTO TABLE lt_bind.
        ENDIF.
        LOOP AT is_signature-outputs INTO DATA(ls_output).
          DATA lr_output TYPE REF TO data.
          CREATE DATA lr_output TYPE (ls_output-field-rollname).
          INSERT VALUE #( name = ls_output-name kind = abap_func_importing value = lr_output )
            INTO TABLE lt_bind.
        ENDLOOP.

        DATA(lt_exceptions) = exception_table( is_signature ).
        CALL FUNCTION is_signature-funcname
          PARAMETER-TABLE lt_bind
          EXCEPTION-TABLE lt_exceptions.
        DATA(lv_subrc) = sy-subrc.
      CATCH cx_sy_dyn_call_error cx_sy_create_data_error INTO DATA(lx_call).
        RAISE EXCEPTION TYPE zcx_agent_data
          EXPORTING textid   = zcx_agent_data=>function_failed
                    previous = lx_call
                    iv_v1    = is_signature-funcname
                    iv_v2    = `the call could not be made`.
    ENDTRY.

    IF lv_subrc <> 0.
      DATA(lv_exception) = VALUE #( lt_exceptions[ value = lv_subrc ]-name DEFAULT `OTHERS` ).
      RAISE EXCEPTION TYPE zcx_agent_data
        EXPORTING textid = zcx_agent_data=>function_failed
                  iv_v1  = is_signature-funcname
                  iv_v2  = lv_exception.
    ENDIF.

    rr_data = COND #( WHEN lr_table IS BOUND THEN lr_table
                      ELSE output_structure( is_signature = is_signature it_bind = lt_bind ) ).
  ENDMETHOD.

  METHOD flat_param.
    DATA lv_type TYPE string.
    rs_param-name     = is_row-parameter.
    rs_param-optional = is_row-optional.
    lv_type = is_row-structure.
    IF lv_type IS INITIAL.
      RETURN.
    ENDIF.
    IF lv_type CP 'SY-*'.
      lv_type = |SYST-{ substring( val = lv_type off = 3 ) }|.
    ENDIF.
    cl_abap_typedescr=>describe_by_name(
      EXPORTING  p_name         = lv_type
      RECEIVING  p_descr_ref    = DATA(lo_type)
      EXCEPTIONS type_not_found = 1
                 OTHERS         = 2 ).
    IF sy-subrc <> 0 OR lo_type->kind <> cl_abap_typedescr=>kind_elem.
      RETURN.
    ENDIF.
    DATA(lo_elem) = CAST cl_abap_elemdescr( lo_type ).
    lo_elem->get_ddic_field(
      RECEIVING  p_flddescr   = DATA(ls_dfies)
      EXCEPTIONS not_found    = 1
                 no_ddic_type = 2
                 OTHERS       = 3 ).
    IF sy-subrc = 0 AND ls_dfies-rollname IS NOT INITIAL.
      rs_param-field = zcl_agent_data_fields=>edm_for( ls_dfies ).
      rs_param-field-fieldname = is_row-parameter.
      rs_param-field-is_key    = abap_false.
      RETURN.
    ENDIF.
    " Built-in types have no DDIC field: only the two with a stable data element.
    CASE lo_elem->type_kind.
      WHEN cl_abap_typedescr=>typekind_int.
        rs_param-field = VALUE #( fieldname = is_row-parameter edm_type = zcl_agent_data_fields=>c_edm-int32
                                  rollname = 'INT4' label = is_row-parameter ).
      WHEN cl_abap_typedescr=>typekind_string.
        rs_param-field = VALUE #( fieldname = is_row-parameter edm_type = zcl_agent_data_fields=>c_edm-string
                                  rollname = 'STRING' label = is_row-parameter ).
    ENDCASE.
  ENDMETHOD.

  METHOD table_line_of.
    cl_abap_typedescr=>describe_by_name(
      EXPORTING  p_name         = is_row-structure
      RECEIVING  p_descr_ref    = DATA(lo_type)
      EXCEPTIONS type_not_found = 1
                 OTHERS         = 2 ).
    IF sy-subrc <> 0 OR lo_type->kind <> cl_abap_typedescr=>kind_table.
      RETURN.
    ENDIF.
    DATA(lo_line) = CAST cl_abap_tabledescr( lo_type )->get_table_line_type( ).
    IF lo_line->kind = cl_abap_typedescr=>kind_struct AND lo_line->is_ddic_type( ) = abap_true.
      rv_line = lo_line->get_relative_name( ).
    ENDIF.
  ENDMETHOD.

  METHOD bind_inputs.
    LOOP AT it_parameters INTO DATA(ls_value).
      DATA(lv_name) = to_upper( ls_value-name ).
      IF NOT line_exists( is_signature-inputs[ name = lv_name ] ).
        RAISE EXCEPTION TYPE zcx_agent_data
          EXPORTING textid = zcx_agent_data=>invalid_parameter
                    iv_v1  = lv_name.
      ENDIF.
    ENDLOOP.
    LOOP AT is_signature-inputs INTO DATA(ls_input).
      DATA(lv_value) = VALUE #( it_parameters[ name = ls_input-name ]-value OPTIONAL ).
      IF lv_value IS INITIAL.
        IF ls_input-optional = abap_false.
          RAISE EXCEPTION TYPE zcx_agent_data
            EXPORTING textid = zcx_agent_data=>invalid_parameter
                      iv_v1  = ls_input-name.
        ENDIF.
        CONTINUE.
      ENDIF.
      DATA lr_input TYPE REF TO data.
      FIELD-SYMBOLS <lv_input> TYPE any.
      TRY.
          CREATE DATA lr_input TYPE (ls_input-field-rollname).
          ASSIGN lr_input->* TO <lv_input>.
          <lv_input> = lv_value.
        CATCH cx_sy_conversion_error cx_sy_create_data_error INTO DATA(lx_value).
          RAISE EXCEPTION TYPE zcx_agent_data
            EXPORTING textid   = zcx_agent_data=>invalid_parameter
                      previous = lx_value
                      iv_v1    = ls_input-name.
      ENDTRY.
      INSERT VALUE #( name = ls_input-name kind = abap_func_exporting value = lr_input )
        INTO TABLE ct_bind.
    ENDLOOP.
  ENDMETHOD.

  METHOD output_structure.
    DATA lt_components TYPE cl_abap_structdescr=>component_table.
    FIELD-SYMBOLS <ls_result> TYPE any.
    FIELD-SYMBOLS <lv_target> TYPE any.
    FIELD-SYMBOLS <lv_source> TYPE any.

    LOOP AT is_signature-outputs INTO DATA(ls_output).
      APPEND VALUE #( name = ls_output-name
                      type = CAST cl_abap_datadescr(
                               cl_abap_typedescr=>describe_by_name( ls_output-field-rollname ) ) )
        TO lt_components.
    ENDLOOP.
    DATA(lo_struct) = cl_abap_structdescr=>get( lt_components ).
    CREATE DATA rr_data TYPE HANDLE lo_struct.
    ASSIGN rr_data->* TO <ls_result>.
    LOOP AT is_signature-outputs INTO ls_output.
      ASSIGN COMPONENT ls_output-name OF STRUCTURE <ls_result> TO <lv_target>.
      ASSIGN it_bind[ name = ls_output-name ]-value->* TO <lv_source>.
      <lv_target> = <lv_source>.
    ENDLOOP.
  ENDMETHOD.

  METHOD exception_table.
    DATA lv_value TYPE i.
    LOOP AT is_signature-exceptions INTO DATA(lv_name).
      lv_value = sy-tabix.
      INSERT VALUE #( name = lv_name value = lv_value ) INTO TABLE rt_table.
    ENDLOOP.
    INSERT VALUE #( name = `OTHERS` value = lv_value + 1 ) INTO TABLE rt_table.
  ENDMETHOD.

ENDCLASS.
