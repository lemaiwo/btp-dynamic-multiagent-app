"! The dynamic SELECT of the agent data service: field list, WHERE, ORDER BY,
"! row cap and count; every name is checked with CL_ABAP_DYN_PRG.
CLASS zcl_agent_data_query DEFINITION
  PUBLIC
  FINAL
  CREATE PUBLIC.

  PUBLIC SECTION.
    TYPES:
      BEGIN OF ty_order,
        fieldname  TYPE string,
        descending TYPE abap_bool,
      END OF ty_order.
    TYPES tt_order TYPE STANDARD TABLE OF ty_order WITH DEFAULT KEY.
    TYPES:
      BEGIN OF ty_key_value,
        name  TYPE string,
        value TYPE string,
      END OF ty_key_value.
    TYPES tt_key_values TYPE STANDARD TABLE OF ty_key_value WITH DEFAULT KEY.
    TYPES:
      BEGIN OF ty_request,
        object_name TYPE string,
        object_type TYPE zagent_object_type,
        fields      TYPE zcl_agent_data_fields=>tt_fields,
        select      TYPE string_table,
        where       TYPE string,
        orderby     TYPE tt_order,
        top         TYPE i,
        skip        TYPE i,
        max_rows    TYPE i,
        with_count  TYPE abap_bool,
      END OF ty_request.
    TYPES:
      BEGIN OF ty_result,
        data      TYPE REF TO data,
        row_count TYPE i,
        count     TYPE i,
      END OF ty_result.

    "! Rows of one page, capped at the object's maximum.
    METHODS select
      IMPORTING is_request       TYPE ty_request
      RETURNING VALUE(rs_result) TYPE ty_result
      RAISING   zcx_agent_data.

    "! One row by its key values (all key fields required).
    METHODS select_by_key
      IMPORTING is_request       TYPE ty_request
                it_keys          TYPE tt_key_values
      RETURNING VALUE(rs_result) TYPE ty_result
      RAISING   zcx_agent_data.

    "! $top after the cap: 0 or above the maximum gives the maximum.
    CLASS-METHODS effective_top
      IMPORTING iv_top        TYPE i
                iv_max_rows   TYPE i
      RETURNING VALUE(rv_top) TYPE i.

    "! Validated, comma separated field list (keys always included).
    METHODS field_list
      IMPORTING is_request     TYPE ty_request
      RETURNING VALUE(rv_list) TYPE string
      RAISING   zcx_agent_data.

    "! Validated ORDER BY clause; PRIMARY KEY when none is requested.
    METHODS order_clause
      IMPORTING is_request       TYPE ty_request
      RETURNING VALUE(rv_clause) TYPE string
      RAISING   zcx_agent_data.

    "! WHERE clause of a key read, values quoted.
    METHODS key_condition
      IMPORTING is_request       TYPE ty_request
                it_keys          TYPE tt_key_values
      RETURNING VALUE(rv_clause) TYPE string
      RAISING   zcx_agent_data.
"! The WHERE clause after a token check: literals, numbers, operators and
    "! exposed columns only, so no subquery, host variable or hidden field.
    METHODS checked_where
      IMPORTING is_request      TYPE ty_request
      RETURNING VALUE(rv_where) TYPE string
      RAISING   zcx_agent_data.

  PRIVATE SECTION.
    METHODS checked_source
      IMPORTING is_request     TYPE ty_request
      RETURNING VALUE(rv_name) TYPE string
      RAISING   zcx_agent_data.

    METHODS checked_column
      IMPORTING is_request     TYPE ty_request
                iv_name        TYPE csequence
      RETURNING VALUE(rv_name) TYPE string
      RAISING   zcx_agent_data.

ENDCLASS.


CLASS zcl_agent_data_query IMPLEMENTATION.

  METHOD select.
    DATA lr_table TYPE REF TO data.
    FIELD-SYMBOLS <lt_table> TYPE STANDARD TABLE.

    DATA(lv_from)   = checked_source( is_request ).
    DATA(lv_fields) = field_list( is_request ).
    DATA(lv_order)  = order_clause( is_request ).
    DATA(lv_where)  = checked_where( is_request ).
    DATA(lv_top)    = effective_top( iv_top = is_request-top iv_max_rows = is_request-max_rows ).
    DATA(lv_skip)   = nmax( val1 = is_request-skip val2 = 0 ).

    TRY.
        CREATE DATA lr_table TYPE STANDARD TABLE OF (lv_from).
        ASSIGN lr_table->* TO <lt_table>.
        SELECT (lv_fields) FROM (lv_from)
          WHERE (lv_where)
          ORDER BY (lv_order)
          INTO CORRESPONDING FIELDS OF TABLE @<lt_table>
          UP TO @lv_top ROWS
          OFFSET @lv_skip.
        rs_result-row_count = lines( <lt_table> ).
        IF is_request-with_count = abap_true.
          SELECT COUNT(*) FROM (lv_from) WHERE (lv_where) INTO @rs_result-count.
        ENDIF.
      CATCH cx_sy_dynamic_osql_error cx_sy_open_sql_db cx_sy_create_data_error INTO DATA(lx_sql).
        RAISE EXCEPTION TYPE zcx_agent_data
          EXPORTING textid   = zcx_agent_data=>query_failed
                    previous = lx_sql
                    iv_v1    = lv_from.
    ENDTRY.
    rs_result-data = lr_table.
  ENDMETHOD.

  METHOD select_by_key.
    DATA(ls_request) = is_request.
    ls_request-where   = key_condition( is_request = is_request it_keys = it_keys ).
    ls_request-top     = 1.
    ls_request-skip    = 0.
    CLEAR: ls_request-orderby, ls_request-with_count.
    rs_result = select( ls_request ).
    IF rs_result-row_count = 0.
      RAISE EXCEPTION TYPE zcx_agent_data
        EXPORTING textid = zcx_agent_data=>not_found
                  iv_v1  = is_request-object_name.
    ENDIF.
  ENDMETHOD.

  METHOD effective_top.
    DATA(lv_max) = COND i( WHEN iv_max_rows > 0 THEN iv_max_rows
                           ELSE zcl_agent_data_catalog=>c_default_max_rows ).
    rv_top = COND #( WHEN iv_top > 0 AND iv_top < lv_max THEN iv_top ELSE lv_max ).
  ENDMETHOD.

  METHOD field_list.
    DATA lt_names TYPE string_table.
    IF is_request-select IS INITIAL.
      lt_names = VALUE #( FOR ls_f IN is_request-fields ( CONV string( ls_f-fieldname ) ) ).
    ELSE.
      lt_names = VALUE #( FOR ls_k IN is_request-fields WHERE ( is_key = abap_true ) ( CONV string( ls_k-fieldname ) ) ).
      LOOP AT is_request-select INTO DATA(lv_select).
        DATA(lv_upper) = to_upper( lv_select ).
        IF NOT line_exists( lt_names[ table_line = lv_upper ] ).
          APPEND lv_upper TO lt_names.
        ENDIF.
      ENDLOOP.
    ENDIF.
    LOOP AT lt_names INTO DATA(lv_name).
      DATA(lv_column) = checked_column( is_request = is_request iv_name = lv_name ).
      rv_list = COND #( WHEN rv_list IS INITIAL THEN lv_column ELSE |{ rv_list }, { lv_column }| ).
    ENDLOOP.
  ENDMETHOD.

  METHOD order_clause.
    LOOP AT is_request-orderby INTO DATA(ls_order).
      DATA(lv_column) = checked_column( is_request = is_request iv_name = ls_order-fieldname ).
      DATA(lv_part) = |{ lv_column } { COND #( WHEN ls_order-descending = abap_true THEN `DESCENDING` ELSE `ASCENDING` ) }|.
      rv_clause = COND #( WHEN rv_clause IS INITIAL THEN lv_part ELSE |{ rv_clause }, { lv_part }| ).
    ENDLOOP.
    IF rv_clause IS INITIAL.
      rv_clause = `PRIMARY KEY`.
    ENDIF.
  ENDMETHOD.

  METHOD key_condition.
    LOOP AT is_request-fields INTO DATA(ls_field) WHERE is_key = abap_true.
      DATA(lv_column) = checked_column( is_request = is_request iv_name = ls_field-fieldname ).
      READ TABLE it_keys INTO DATA(ls_key) WITH KEY name = ls_field-fieldname.
      DATA(lv_found) = xsdbool( sy-subrc = 0 ).
      IF ls_field-is_client = abap_true.
        " The client is handled by ABAP SQL and may not be in a WHERE clause;
        " another client's key simply does not exist for this caller.
        IF lv_found = abap_true AND ls_key-value <> sy-mandt.
          RAISE EXCEPTION TYPE zcx_agent_data
            EXPORTING textid = zcx_agent_data=>not_found
                      iv_v1  = is_request-object_name.
        ENDIF.
        CONTINUE.
      ENDIF.
      IF lv_found = abap_false.
        RAISE EXCEPTION TYPE zcx_agent_data
          EXPORTING textid = zcx_agent_data=>invalid_parameter
                    iv_v1  = ls_field-fieldname.
      ENDIF.
      DATA(lv_part) = |{ lv_column } = { cl_abap_dyn_prg=>quote( ls_key-value ) }|.
      rv_clause = COND #( WHEN rv_clause IS INITIAL THEN lv_part ELSE |{ rv_clause } AND { lv_part }| ).
    ENDLOOP.
  ENDMETHOD.

  METHOD checked_source.
    TRY.
        IF is_request-object_type = 'TABL' OR is_request-object_type = 'VIEW'.
          rv_name = cl_abap_dyn_prg=>check_table_or_view_name_str(
                      val      = to_upper( is_request-object_name )
                      packages = `` ).
        ELSE.
          rv_name = cl_abap_dyn_prg=>check_column_name( to_upper( is_request-object_name ) ).
        ENDIF.
      CATCH cx_abap_not_a_table cx_abap_not_in_package cx_abap_invalid_name INTO DATA(lx_name).
        RAISE EXCEPTION TYPE zcx_agent_data
          EXPORTING textid   = zcx_agent_data=>invalid_name
                    previous = lx_name
                    iv_v1    = is_request-object_name.
    ENDTRY.
  ENDMETHOD.

  METHOD checked_column.
    DATA(lv_upper) = to_upper( iv_name ).
    IF NOT line_exists( is_request-fields[ fieldname = lv_upper ] ).
      RAISE EXCEPTION TYPE zcx_agent_data
        EXPORTING textid = zcx_agent_data=>field_not_exposed
                  iv_v1  = lv_upper.
    ENDIF.
    TRY.
        rv_name = cl_abap_dyn_prg=>check_column_name( lv_upper ).
      CATCH cx_abap_invalid_name INTO DATA(lx_name).
        RAISE EXCEPTION TYPE zcx_agent_data
          EXPORTING textid   = zcx_agent_data=>invalid_name
                    previous = lx_name
                    iv_v1    = lv_upper.
    ENDTRY.
  ENDMETHOD.

  METHOD checked_where.
    CONSTANTS lc_keywords TYPE string VALUE ` AND OR NOT LIKE IN BETWEEN ESCAPE IS NULL EQ NE LT GT LE GE UPPER LOWER `.
    DATA(lv_where)  = is_request-where.
    DATA(lv_length) = strlen( lv_where ).
    DATA(lv_offset) = 0.

    WHILE lv_offset < lv_length.
      DATA(lv_char) = substring( val = lv_where off = lv_offset len = 1 ).
      IF lv_char = ` ` OR lv_char = `(` OR lv_char = `)` OR lv_char = `,`.
        lv_offset += 1.
      ELSEIF lv_char = `=` OR lv_char = `<` OR lv_char = `>`.
        lv_offset += 1.
      ELSEIF lv_char = `'`.
        " A literal ends at the first quote that is not doubled.
        lv_offset += 1.
        DATA(lv_closed) = abap_false.
        WHILE lv_offset < lv_length AND lv_closed = abap_false.
          IF substring( val = lv_where off = lv_offset len = 1 ) <> `'`.
            lv_offset += 1.
          ELSEIF lv_offset + 1 < lv_length AND substring( val = lv_where off = lv_offset + 1 len = 1 ) = `'`.
            lv_offset += 2.
          ELSE.
            lv_offset += 1.
            lv_closed = abap_true.
          ENDIF.
        ENDWHILE.
        IF lv_closed = abap_false.
          RAISE EXCEPTION TYPE zcx_agent_data
            EXPORTING textid = zcx_agent_data=>invalid_name
                      iv_v1  = `filter`.
        ENDIF.
      ELSE.
        DATA(lv_start) = lv_offset.
        WHILE lv_offset < lv_length
          AND NOT contains( val = ` ()=<>,'` sub = substring( val = lv_where off = lv_offset len = 1 ) ).
          lv_offset += 1.
        ENDWHILE.
        DATA(lv_token) = to_upper( substring( val = lv_where off = lv_start len = lv_offset - lv_start ) ).
        IF contains( val = lc_keywords sub = | { lv_token } | )
           OR matches( val = lv_token pcre = `[+-]?\d+(\.\d+)?` ).
          CONTINUE.
        ENDIF.
        checked_column( is_request = is_request iv_name = lv_token ).
        IF VALUE #( is_request-fields[ fieldname = lv_token ]-is_client OPTIONAL ) = abap_true.
          RAISE EXCEPTION TYPE zcx_agent_data
            EXPORTING textid = zcx_agent_data=>field_not_exposed
                      iv_v1  = lv_token.
        ENDIF.
      ENDIF.
    ENDWHILE.
    rv_where = lv_where.
  ENDMETHOD.
ENDCLASS.
